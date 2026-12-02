#!/usr/bin/env python3
"""
Servidor local do Matawas Stories.
Serve a interface web e carrega as variáveis de ambiente com segurança do arquivo .env.
"""

import base64
import http.server
import io
import json
import os
import re
import socketserver
import subprocess
import tempfile
import threading
import urllib.parse
import shutil
import time
import uuid

PORT = 3000
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
YOUTUBE_PENDING_UPLOADS = {}
YOUTUBE_AUTH_LOCK = threading.Lock()
YOUTUBE_AUTH_IN_PROGRESS = False

def carregar_env():
    """Lê o arquivo .env e retorna um dicionário com as variáveis."""
    env_vars = {
        "GEMINI_API_KEY": "",
        "GEMINI_IMAGE_MODEL": "gemini-3.1-flash-image",
        "GEMINI_LLM_MODEL": "gemini-3.8-flash",
        "PORT": 3000
    }
    
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip("'").strip('"')
                    env_vars[key] = val
                    os.environ[key] = val

    if "PORT" in env_vars:
        try:
            env_vars["PORT"] = int(env_vars["PORT"])
            if env_vars["PORT"] == 8080:
                env_vars["PORT"] = 3000
        except ValueError:
            env_vars["PORT"] = 3000

    return env_vars

ENV = carregar_env()
PORT = ENV.get("PORT", 3000)

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
TRILHAS_DIR = os.path.join(PROJECT_DIR, "trilhas")
TRILHAS_CATALOGO_PATH = os.path.join(TRILHAS_DIR, "catalogo.json")
CLIENT_SECRET_PATH = os.path.join(PROJECT_DIR, "client_secret.json")
YOUTUBE_TOKEN_PATH = os.path.join(PROJECT_DIR, "youtube_token.json")


def resolver_caminho_trilha(trilha_rel):
    """Resolve com segurança o caminho de uma trilha na raiz ou em trilhas/."""
    if not trilha_rel or trilha_rel == "none":
        return None
    norm = os.path.normpath(trilha_rel).lstrip(os.sep)
    if ".." in norm.split(os.sep):
        return None
    candidato = os.path.join(PROJECT_DIR, norm)
    if os.path.isfile(candidato):
        return candidato
    candidato_sub = os.path.join(TRILHAS_DIR, os.path.basename(norm))
    if os.path.isfile(candidato_sub):
        return candidato_sub
    return None


def listar_trilhas_disponiveis():
    """Retorna a trilha oficial + trilhas personalizadas salvas em trilhas/."""
    trilhas = []
    if os.path.isfile(os.path.join(PROJECT_DIR, "trilha_oficial.mp3")):
        trilhas.append({
            "file": "trilha_oficial.mp3",
            "nome": "Trilha Oficial (Deep Flute + Rising Soul)",
            "clima": "epico",
            "padrao": True
        })

    catalogo = []
    if os.path.isfile(TRILHAS_CATALOGO_PATH):
        try:
            with open(TRILHAS_CATALOGO_PATH, "r", encoding="utf-8") as f:
                catalogo = json.load(f)
                if not isinstance(catalogo, list):
                    catalogo = []
        except Exception:
            catalogo = []

    vistos = {"trilha_oficial.mp3"}
    for item in catalogo:
        rel = item.get("file", "")
        if rel and rel not in vistos and resolver_caminho_trilha(rel):
            vistos.add(rel)
            trilhas.append({
                "file": rel,
                "nome": item.get("nome") or os.path.basename(rel),
                "clima": item.get("clima") or "epico",
                "padrao": False
            })

    if os.path.isdir(TRILHAS_DIR):
        for fname in sorted(os.listdir(TRILHAS_DIR)):
            if fname.lower().endswith((".mp3", ".wav", ".m4a", ".aac", ".ogg")):
                rel = f"trilhas/{fname}"
                if rel not in vistos:
                    vistos.add(rel)
                    trilhas.append({
                        "file": rel,
                        "nome": os.path.splitext(fname)[0].replace("_", " "),
                        "clima": "epico",
                        "padrao": False
                    })

    return trilhas


def salvar_catalogo_trilhas(lista_custom):
    os.makedirs(TRILHAS_DIR, exist_ok=True)
    with open(TRILHAS_CATALOGO_PATH, "w", encoding="utf-8") as f:
        json.dump(lista_custom, f, ensure_ascii=False, indent=2)


def detectar_encoder_gpu_ffmpeg():
    """Detecta se o FFmpeg local suporta h264_videotoolbox (GPU Apple Mac)."""
    try:
        out = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, timeout=4).decode("utf-8", errors="ignore")
        if "h264_videotoolbox" in out:
            return "h264_videotoolbox"
    except Exception:
        pass
    return "libx264"


def renderizar_video_turbo_ffmpeg(payload):
    """Renderiza 16:9 ou 9:16 direto via Pillow + FFmpeg (GPU VideoToolbox no Mac)."""
    from PIL import Image

    cards_b64 = payload.get("cards") or []
    if not cards_b64:
        raise ValueError("Nenhum card enviado para renderização turbo.")

    target_w = int(payload.get("targetW", 1920))
    target_h = int(payload.get("targetH", 1080))
    fps = max(15, min(60, int(payload.get("fps", 24))))
    dur_por_card = float(payload.get("durPorCard", 5.0))
    is_shorts = bool(payload.get("isShorts", False))
    enable_intro = (not is_shorts) and bool(payload.get("enableIntro", True))
    end_screen_dur = 0.0 if is_shorts else float(payload.get("endScreenDur", 8.0))
    trilha_rel = payload.get("trilha", "trilha_oficial.mp3")

    # Decodifica cards uma única vez
    card_imgs = []
    for b64 in cards_b64:
        raw = b64.split(",", 1)[1] if "," in b64 else b64
        img = Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")
        card_imgs.append(img)

    num_cards = len(card_imgs)
    intro_dur = 8.2 if enable_intro else 0.0
    scroll_cards_dur = (num_cards * dur_por_card) if is_shorts else (max(4.0, (num_cards - 1) * dur_por_card) if enable_intro else (num_cards * dur_por_card))
    total_dur = scroll_cards_dur if is_shorts else (intro_dur + scroll_cards_dur + end_screen_dur)
    total_frames = max(1, int(round(total_dur * fps)))

    # Escala de coordenadas para 16:9 ou 9:16
    scale = (target_w / 1080.0) if is_shorts else (target_w / 1920.0)

    if is_shorts:
        card_w = max(16, int(round(860 * scale)))
        card_h = max(16, int(round(1440 * scale)))
        gap = int(round(50 * scale))
        step = card_w + gap
        cy = int(round(160 * scale))
        hero_x = (target_w - card_w) // 2
        resized_cards = [im.resize((card_w, card_h), Image.Resampling.LANCZOS) for im in card_imgs]
    else:
        card_w = max(16, int(round(620 * scale)))
        card_h = max(16, int(round(1040 * scale)))
        gap = int(round(25 * scale))
        margin = int(round(20 * scale))
        step = card_w + gap
        top_y = int(round(20 * scale))
        resized_cards = [im.resize((card_w, card_h), Image.Resampling.LANCZOS) for im in card_imgs]
        total_faixa_w = (num_cards * card_w) + ((num_cards - 1) * gap) + (margin * 2)
        extra_scroll_w = int(round(card_w * 2 + gap)) if end_screen_dur > 0 else 0
        max_deslocamento = max(0, total_faixa_w - target_w + extra_scroll_w)

    temp_out = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    temp_out.close()

    trilha_path = resolver_caminho_trilha(trilha_rel)
    encoder_v = detectar_encoder_gpu_ffmpeg()

    def montar_cmd_ffmpeg(enc_name):
        cmd = [
            "ffmpeg", "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", f"{target_w}x{target_h}",
            "-r", str(fps),
            "-i", "-"
        ]
        if trilha_path:
            cmd += ["-stream_loop", "-1", "-i", trilha_path, "-map", "0:v:0", "-map", "1:a:0"]
        else:
            cmd += ["-map", "0:v:0"]

        if enc_name == "h264_videotoolbox":
            bitrate_str = "8M" if max(target_w, target_h) >= 1920 else "4.5M"
            cmd += ["-c:v", "h264_videotoolbox", "-b:v", bitrate_str, "-pix_fmt", "yuv420p", "-allow_sw", "1"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p"]

        if trilha_path:
            fade_start = max(0.0, total_dur - 1.5)
            cmd += [
                "-t", f"{total_dur:.3f}",
                "-filter:a", f"afade=t=out:st={fade_start:.2f}:d=1.5",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100"
            ]
        cmd += ["-movflags", "+faststart", temp_out.name]
        return cmd

    bg_color = (10, 11, 14) if is_shorts else (15, 16, 19)
    base_bg = Image.new("RGB", (target_w, target_h), bg_color)

    def gerar_frames_para_proc(proc):
        for frame_idx in range(total_frames):
            tempo = frame_idx / float(fps)
            canvas = base_bg.copy()

            if is_shorts:
                c_dur = dur_por_card or 5.0
                card_idx = min(num_cards - 1, int(tempo // c_dur))
                tempo_no_card = tempo - (card_idx * c_dur)
                trans_dur = min(0.95, c_dur * 0.28)
                em_transicao = card_idx < num_cards - 1 and tempo_no_card >= (c_dur - trans_dur)
                t_prog = ((tempo_no_card - (c_dur - trans_dur)) / trans_dur) if em_transicao else 0.0
                ease = t_prog * t_prog * (3.0 - 2.0 * t_prog)

                if card_idx == num_cards - 1:
                    scroll_x = (card_idx * step) + (min(1.0, tempo_no_card / c_dur) * (16 * scale))
                elif em_transicao:
                    scroll_x = (card_idx * step) + (14 * scale) + (ease * (step - (14 * scale)))
                else:
                    scroll_x = (card_idx * step) + ((tempo_no_card / max(0.1, c_dur - trans_dur)) * (14 * scale))

                first_i = max(0, card_idx - 1)
                last_i = min(num_cards - 1, card_idx + 2)
                for i in range(first_i, last_i + 1):
                    px = int(round(hero_x + (i * step) - scroll_x))
                    if px + card_w >= 0 and px <= target_w:
                        canvas.paste(resized_cards[i], (px, cy))
            else:
                if enable_intro and tempo < intro_dur:
                    slots = [
                        (int(round(20 * scale)), 0.2),
                        (int(round(665 * scale)), 2.4),
                        (int(round(1310 * scale)), 4.6)
                    ]
                    for i, (sx, show_t) in enumerate(slots):
                        if i < num_cards and tempo >= show_t:
                            canvas.paste(resized_cards[i], (sx, top_y))
                else:
                    tempo_scroll = (tempo - intro_dur) if enable_intro else tempo
                    prog = min(1.0, max(0.0, tempo_scroll / max(0.1, scroll_cards_dur)))
                    rampa = min(0.08, 1.2 / max(0.1, scroll_cards_dur))
                    if prog < rampa and rampa > 0:
                        t = prog / rampa
                        prog = rampa * (t * t * (3.0 - 2.0 * t))
                    scroll_x = prog * max_deslocamento
                    min_x = scroll_x - card_w
                    max_x = scroll_x + target_w
                    first_i = max(0, int((min_x - margin) // step))
                    last_i = min(num_cards - 1, int((max_x - margin) // step) + 1)
                    for i in range(first_i, last_i + 1):
                        px = int(round((margin + i * step) - scroll_x))
                        if px + card_w >= 0 and px <= target_w:
                            canvas.paste(resized_cards[i], (px, top_y))

            proc.stdin.write(canvas.tobytes())

    try:
        encoders_tentar = [encoder_v, "libx264"] if encoder_v != "libx264" else ["libx264"]
        ultimo_erro = ""
        for enc in encoders_tentar:
            proc = subprocess.Popen(
                montar_cmd_ffmpeg(enc),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            try:
                gerar_frames_para_proc(proc)
                if proc.stdin:
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.stdin = None
            except BrokenPipeError:
                if proc.stdin:
                    try: proc.stdin.close()
                    except Exception: pass
                    proc.stdin = None
            stderr_out = proc.stderr.read() if proc.stderr else b""
            proc.wait(timeout=300)
            if proc.returncode == 0 and os.path.isfile(temp_out.name) and os.path.getsize(temp_out.name) > 1000:
                with open(temp_out.name, "rb") as f:
                    return f.read(), enc
            ultimo_erro = stderr_out.decode("utf-8", errors="ignore")[-400:]
        raise RuntimeError(f"FFmpeg falhou: {ultimo_erro}")
    finally:
        if os.path.exists(temp_out.name):
            try:
                os.remove(temp_out.name)
            except Exception:
                pass


def obter_credenciais_youtube():
    """Carrega e atualiza credenciais OAuth 2.0 do YouTube se existirem."""
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError:
        return None, "Bibliotecas Google não instaladas"

    if not os.path.isfile(YOUTUBE_TOKEN_PATH):
        return None, None

    try:
        creds = Credentials.from_authorized_user_file(YOUTUBE_TOKEN_PATH, YOUTUBE_SCOPES)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(YOUTUBE_TOKEN_PATH, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        if creds and creds.valid:
            return creds, None
    except Exception as e:
        return None, str(e)
    return None, None


def status_youtube_api():
    """Retorna o estado da integração com YouTube Data API v3."""
    try:
        import googleapiclient  # noqa: F401
        import google_auth_oauthlib  # noqa: F401
        deps_ok = True
    except ImportError:
        deps_ok = False

    has_secret = os.path.isfile(CLIENT_SECRET_PATH)
    creds, err = obter_credenciais_youtube() if deps_ok else (None, None)
    channel_title = None

    if creds:
        try:
            from googleapiclient.discovery import build
            yt = build("youtube", "v3", credentials=creds)
            resp = yt.channels().list(part="snippet", mine=True).execute()
            items = resp.get("items") or []
            if items:
                channel_title = items[0].get("snippet", {}).get("title")
        except Exception:
            pass

    return {
        "ok": True,
        "depsInstalled": deps_ok,
        "hasClientSecret": has_secret,
        "authenticated": bool(creds),
        "authInProgress": YOUTUBE_AUTH_IN_PROGRESS,
        "channelTitle": channel_title,
        "error": err
    }

class MatawasRequestHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PROJECT_DIR, **kwargs)

    def log_message(self, format, *args):
        # Mantém a saída limpa
        pass

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Content-Length, X-Requested-With")
        self.end_headers()

    def do_GET(self):
        # Endpoint para entregar as configurações seguras do .env ao frontend
        if self.path == "/api/config":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            
            # Recarrega o .env para pegar alterações sem precisar reiniciar
            current_env = carregar_env()
            resposta = {
                "apiKey": current_env.get("GEMINI_API_KEY", ""),
                "imageModel": current_env.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image"),
                "llmModel": current_env.get("GEMINI_LLM_MODEL", "gemini-3.8-flash"),
                "hasApiKey": bool(current_env.get("GEMINI_API_KEY", "").strip())
            }
            self.wfile.write(json.dumps(resposta).encode("utf-8"))
            return

        # Endpoint para verificar suporte do FFmpeg e GPU no servidor local
        if self.path == "/api/status-ffmpeg":
            tem_ffmpeg = shutil.which("ffmpeg") is not None
            encoder_gpu = detectar_encoder_gpu_ffmpeg() if tem_ffmpeg else None
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps({
                "ok": True,
                "ffmpeg": tem_ffmpeg,
                "turbo": tem_ffmpeg,
                "encoder": encoder_gpu
            }).encode("utf-8"))
            return

        # Banco de trilhas sem copyright (oficial + enviadas pelo usuário)
        if self.path == "/api/trilhas":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "trilhas": listar_trilhas_disponiveis()}, ensure_ascii=False).encode("utf-8"))
            return

        # Status da integração com YouTube Data API v3
        if self.path == "/api/youtube/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps(status_youtube_api(), ensure_ascii=False).encode("utf-8"))
            return

        # Favicon silencioso para evitar 404
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        # Redirecionamento da raiz para o gerador
        if self.path == "/" or self.path == "":
            self.send_response(302)
            self.send_header("Location", "/gerador_cards.html")
            self.end_headers()
            return

        super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/processar-video":
            params = urllib.parse.parse_qs(parsed.query)
            trilha_escolhida = params.get("trilha", ["trilha_oficial.mp3"])[0]

            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                content_length = 0

            if content_length <= 0:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b"Nenhum video enviado.")
                return

            # Processamento de video com FFmpeg para compatibilidade total celular/YouTube
            temp_in = tempfile.NamedTemporaryFile(suffix=".tmp", delete=False)
            temp_out = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
            temp_in.close()
            temp_out.close()

            try:
                remaining = content_length
                with open(temp_in.name, "wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)

                duracao = 15.0
                try:
                    probe_cmd = [
                        "ffprobe", "-v", "error",
                        "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        temp_in.name
                    ]
                    probe_out = subprocess.check_output(probe_cmd, stderr=subprocess.DEVNULL).decode().strip()
                    duracao = float(probe_out) if probe_out else 15.0
                except Exception:
                    duracao = 15.0

                codec_video = "desconhecido"
                try:
                    probe_codec_cmd = [
                        "ffprobe", "-v", "error",
                        "-select_streams", "v:0",
                        "-show_entries", "stream=codec_name",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        temp_in.name
                    ]
                    codec_video = subprocess.check_output(probe_codec_cmd, stderr=subprocess.DEVNULL, timeout=4).decode().strip().lower()
                except Exception:
                    codec_video = "desconhecido"

                trilha_path = resolver_caminho_trilha(trilha_escolhida)
                tem_trilha = bool(trilha_path)

                fade_start = max(0.0, duracao - 1.5)

                # Se o vídeo já foi gerado em H.264 (padrão do WebCodecs), usa -c:v copy para velocidade instantânea (0.3s)
                copiar_video = (codec_video == "h264")
                v_codec_args = ["-c:v", "copy"] if copiar_video else [
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-preset", "ultrafast",
                    "-crf", "21"
                ]

                if tem_trilha:
                    cmd = [
                        "ffmpeg", "-y",
                        "-i", temp_in.name,
                        "-stream_loop", "-1", "-i", trilha_path,
                        "-map", "0:v:0",
                        "-map", "1:a:0",
                        "-sn", "-dn"
                    ] + v_codec_args + [
                        "-t", str(duracao),
                        "-filter:a", f"afade=t=out:st={fade_start:.2f}:d=1.5",
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ar", "44100",
                        "-movflags", "+faststart",
                        temp_out.name
                    ]
                else:
                    cmd = [
                        "ffmpeg", "-y",
                        "-i", temp_in.name,
                        "-sn", "-dn"
                    ] + v_codec_args + [
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ar", "44100",
                        "-movflags", "+faststart",
                        temp_out.name
                    ]

                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore")[-400:])

                with open(temp_out.name, "rb") as f:
                    final_bytes = f.read()

                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(final_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Disposition", 'attachment; filename="video_matawas_stories.mp4"')
                self.end_headers()
                self.wfile.write(final_bytes)
                return

            except Exception as err:
                self.send_response(500)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(f"Erro ao processar video: {err}".encode("utf-8"))
                return
            finally:
                if os.path.exists(temp_in.name):
                    try: os.remove(temp_in.name)
                    except Exception: pass
                if os.path.exists(temp_out.name):
                    try: os.remove(temp_out.name)
                    except Exception: pass

        # Upload de nova trilha sonora sem copyright para a pasta trilhas/
        if parsed.path == "/api/trilhas/upload":
            params = urllib.parse.parse_qs(parsed.query)
            nome_raw = (params.get("nome", ["Nova Trilha"])[0] or "Nova Trilha").strip()
            clima = (params.get("clima", ["epico"])[0] or "epico").strip().lower()
            ext_raw = (params.get("ext", ["mp3"])[0] or "mp3").strip().lower().lstrip(".")
            if ext_raw not in ("mp3", "wav", "m4a", "aac", "ogg"):
                ext_raw = "mp3"
            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                content_length = 0
            if content_length <= 0 or content_length > 60 * 1024 * 1024:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b"Arquivo de audio invalido ou maior que 60MB.")
                return
            try:
                os.makedirs(TRILHAS_DIR, exist_ok=True)
                slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", nome_raw).strip("_")[:48] or "trilha"
                fname = f"{slug}_{int(time.time())}.{ext_raw}"
                dest_path = os.path.join(TRILHAS_DIR, fname)
                remaining = content_length
                with open(dest_path, "wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)

                catalogo_atual = [t for t in listar_trilhas_disponiveis() if not t.get("padrao")]
                catalogo_atual.append({
                    "file": f"trilhas/{fname}",
                    "nome": nome_raw,
                    "clima": clima
                })
                salvar_catalogo_trilhas(catalogo_atual)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "trilha": {"file": f"trilhas/{fname}", "nome": nome_raw, "clima": clima},
                    "trilhas": listar_trilhas_disponiveis()
                }, ensure_ascii=False).encode("utf-8"))
                return
            except Exception as err:
                self.send_response(500)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(f"Erro ao salvar trilha: {err}".encode("utf-8"))
                return

        # Renderização ultrarrápida via FFmpeg/VideoToolbox GPU no servidor local (Modo Turbo Mac)
        if parsed.path == "/api/renderizar-turbo":
            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                content_length = 0
            if content_length <= 0:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b"Payload vazio.")
                return
            try:
                body_bytes = self.rfile.read(content_length)
                payload = json.loads(body_bytes.decode("utf-8"))
                mp4_bytes, enc_usado = renderizar_video_turbo_ffmpeg(payload)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.send_header("X-Matawas-Encoder", enc_usado)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(mp4_bytes)
                return
            except Exception as err:
                self.send_response(500)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(f"Erro no Modo Turbo FFmpeg: {err}".encode("utf-8"))
                return

        # Iniciar autenticação OAuth2 do YouTube Data API v3
        if parsed.path == "/api/youtube/auth":
            global YOUTUBE_AUTH_IN_PROGRESS
            if not os.path.isfile(CLIENT_SECRET_PATH):
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": False,
                    "error": "Arquivo client_secret.json não encontrado na pasta do projeto."
                }, ensure_ascii=False).encode("utf-8"))
                return

            def rodar_oauth():
                global YOUTUBE_AUTH_IN_PROGRESS
                with YOUTUBE_AUTH_LOCK:
                    YOUTUBE_AUTH_IN_PROGRESS = True
                    try:
                        from google_auth_oauthlib.flow import InstalledAppFlow
                        flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_PATH, YOUTUBE_SCOPES)
                        creds = flow.run_local_server(port=0, prompt="consent")
                        with open(YOUTUBE_TOKEN_PATH, "w", encoding="utf-8") as f:
                            f.write(creds.to_json())
                    except Exception as e:
                        print("Erro OAuth YouTube:", e)
                    finally:
                        YOUTUBE_AUTH_IN_PROGRESS = False

            if not YOUTUBE_AUTH_IN_PROGRESS:
                threading.Thread(target=rodar_oauth, daemon=True).start()

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps({
                "ok": True,
                "message": "Janela de login do Google aberta no navegador! Conclua a autorização e clique em Atualizar Status."
            }, ensure_ascii=False).encode("utf-8"))
            return

        # Passo 1 do Upload YouTube: salva metadados e thumbnail em memória temporária
        if parsed.path == "/api/youtube/prepare-upload":
            try:
                content_length = int(self.headers.get("Content-Length", 0))
                meta = json.loads(self.rfile.read(content_length).decode("utf-8"))
                upload_id = str(uuid.uuid4())
                YOUTUBE_PENDING_UPLOADS[upload_id] = {
                    "meta": meta,
                    "createdAt": time.time()
                }
                # Limpa uploads pendentes antigos (>30 min)
                agora = time.time()
                for k in list(YOUTUBE_PENDING_UPLOADS.keys()):
                    if agora - YOUTUBE_PENDING_UPLOADS[k]["createdAt"] > 1800:
                        del YOUTUBE_PENDING_UPLOADS[k]
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "uploadId": upload_id}).encode("utf-8"))
                return
            except Exception as err:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(f"Erro ao preparar upload: {err}".encode("utf-8"))
                return

        # Passo 2 do Upload YouTube: recebe o binário .mp4 e sobe direto via YouTube Data API v3
        if parsed.path == "/api/youtube/upload":
            params = urllib.parse.parse_qs(parsed.query)
            upload_id = (params.get("id", [""])[0] or "").strip()
            pending = YOUTUBE_PENDING_UPLOADS.pop(upload_id, None)
            if not pending:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b"Upload ID invalido ou expirado.")
                return

            creds, err = obter_credenciais_youtube()
            if not creds:
                self.send_response(401)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(f"YouTube nao autenticado: {err or 'Faca login primeiro'}".encode("utf-8"))
                return

            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                content_length = 0
            if content_length <= 0:
                self.send_response(400)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b"Arquivo de video vazio.")
                return

            temp_vid = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
            temp_vid.close()
            temp_thumb = None
            try:
                remaining = content_length
                with open(temp_vid.name, "wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)

                from googleapiclient.discovery import build
                from googleapiclient.http import MediaFileUpload

                meta = pending["meta"]
                title = (meta.get("title") or "Matawas Stories Video").strip()[:100]
                description = (meta.get("description") or "").strip()[:5000]
                tags_raw = meta.get("tags") or []
                if isinstance(tags_raw, str):
                    tags_list = [t.strip() for t in tags_raw.split(",") if t.strip()][:30]
                else:
                    tags_list = [str(t).strip() for t in tags_raw if str(t).strip()][:30]

                privacy = (meta.get("privacyStatus") or "unlisted").strip().lower()
                publish_at = (meta.get("publishAt") or "").strip()

                status_body = {
                    "privacyStatus": "private" if publish_at else privacy,
                    "selfDeclaredMadeForKids": False
                }
                if publish_at:
                    status_body["publishAt"] = publish_at

                body = {
                    "snippet": {
                        "title": title,
                        "description": description,
                        "tags": tags_list,
                        "categoryId": "24"  # Entertainment
                    },
                    "status": status_body
                }

                yt = build("youtube", "v3", credentials=creds)
                media = MediaFileUpload(temp_vid.name, mimetype="video/mp4", resumable=True, chunksize=4 * 1024 * 1024)
                req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
                resp_yt = None
                while resp_yt is None:
                    _, resp_yt = req.next_chunk()

                video_id = resp_yt.get("id")
                thumb_ok = False
                thumb_b64 = meta.get("thumbnailBase64") or ""
                if video_id and thumb_b64:
                    try:
                        raw_t = thumb_b64.split(",", 1)[1] if "," in thumb_b64 else thumb_b64
                        temp_thumb = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
                        temp_thumb.write(base64.b64decode(raw_t))
                        temp_thumb.close()
                        yt.thumbnails().set(
                            videoId=video_id,
                            media_body=MediaFileUpload(temp_thumb.name, mimetype="image/jpeg")
                        ).execute()
                        thumb_ok = True
                    except Exception as t_err:
                        print("Aviso ao enviar thumbnail ao YouTube:", t_err)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "videoId": video_id,
                    "studioUrl": f"https://studio.youtube.com/video/{video_id}/edit",
                    "watchUrl": f"https://youtu.be/{video_id}",
                    "thumbnailUploaded": thumb_ok
                }, ensure_ascii=False).encode("utf-8"))
                return
            except Exception as err:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False).encode("utf-8"))
                return
            finally:
                if os.path.exists(temp_vid.name):
                    try: os.remove(temp_vid.name)
                    except Exception: pass
                if temp_thumb and os.path.exists(temp_thumb.name):
                    try: os.remove(temp_thumb.name)
                    except Exception: pass

        self.send_response(404)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Ignora quedas repentinas de conexão do browser
        pass

def iniciar_servidor():
    import threading
    import socket

    def testar_porta_livre(porta):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("", porta))
                return True
        except OSError:
            return False

    portas_ativas = []

    def rodar_porta(porta):
        try:
            server = ReusableThreadingHTTPServer(("", porta), MatawasRequestHandler)
            portas_ativas.append(porta)
            print(f"✓ Servidor Matawas Stories rodando na porta {porta}")
            server.serve_forever()
        except OSError:
            pass
        except Exception:
            pass

    porta_base = ENV.get("PORT", 3000)
    if porta_base == 8080:
        porta_base = 3000

    # Busca portas livres evitando 8080
    candidatas = [porta_base, 3000, 3001, 8090, 8091, 8888]
    portas_para_tentar = []
    for c in candidatas:
        if c != 8080 and c not in portas_para_tentar:
            portas_para_tentar.append(c)

    portas_livres = [p for p in portas_para_tentar if testar_porta_livre(p)]
    if not portas_livres:
        for p in range(3002, 3200):
            if testar_porta_livre(p):
                portas_livres.append(p)
                if len(portas_livres) >= 2:
                    break

    portas_candidatas = portas_livres[:2]
    threads = []
    for p in portas_candidatas:
        t = threading.Thread(target=rodar_porta, args=(p,), daemon=True)
        t.start()
        threads.append(t)

    # Dá um tempo para os sockets subirem
    import time
    time.sleep(0.4)

    def obter_ip_local():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "localhost"

    ip_local = obter_ip_local()
    portas_ativas.sort()

    print("👉 Acesse localmente por qualquer um dos links:")
    for p in portas_ativas:
        print(f"   • http://localhost:{p}")
        if ip_local != "localhost":
            print(f"   • http://{ip_local}:{p}")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nServidor encerrado.")

if __name__ == "__main__":
    iniciar_servidor()

