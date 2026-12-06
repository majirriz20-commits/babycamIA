import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

# Importamos tu módulo probado en la Fase 1
from analizador_ia import crear_cliente_gemini, evaluar_estado_bebe

# ==============================================================================
# 1. CONFIGURACIÓN PRINCIPAL (Cambia esta IP por la de tu ESP32-CAM)
# ==============================================================================
IP_ESP32_CAM = "192.168.100.12"  # <--- PON AQUÍ LA IP DE TU ESP32-CAM
COOLDOWN_SEGUNDOS = 12           # Tiempo mínimo entre llamadas a Gemini API

URL_CAPTURA_CAM = f"http://{IP_ESP32_CAM}/capture"
URL_STREAM_CAM = f"http://{IP_ESP32_CAM}:81/stream"

CARPETA_BASE = Path(__file__).parent
ARCHIVO_FOTO = CARPETA_BASE / "ultima_foto.jpg"
ARCHIVO_AUDIO = CARPETA_BASE / "ultimo_audio.wav"

app = FastAPI(title="BabyCam IA Server")
cliente_gemini = crear_cliente_gemini()

# ==============================================================================
# 2. GESTOR DE CONEXIONES WEBSOCKET (ESP32 DEVKIT + DASHBOARD WEB)
# ==============================================================================
ws_esp32: Optional[WebSocket] = None
clientes_web: set[WebSocket] = set()
ultimo_analisis = 0.0
analisis_en_curso = False


async def notificar_web(payload: dict):
    """Envía un mensaje JSON en tiempo real a todos los navegadores conectados."""
    desconectados = []
    for ws in list(clientes_web):
        try:
            await ws.send_json(payload)
        except Exception:
            desconectados.append(ws)
    for ws in desconectados:
        clientes_web.discard(ws)


async def enviar_angulo_servo(angulo: int):
    """Envía la orden de giro al servomotor SG90 del ESP32 DevKit."""
    angulo = max(0, min(180, int(angulo)))
    if ws_esp32 is not None:
        try:
            await ws_esp32.send_text(f"SERVO:{angulo}")
            await notificar_web({"tipo": "servo", "angulo": angulo})
            print(f"[SERVO] Orden enviada al ESP32: {angulo}°")
        except Exception as e:
            print(f"[ERROR SERVO] No se pudo enviar orden: {e}")
    else:
        print("[AVISO] ESP32 DevKit no conectado por WebSocket.")


# ==============================================================================
# 3. NÚCLEO DE ANÁLISIS MULTIMODAL (FOTO ESP32-CAM + AUDIO INMP441 -> GEMINI)
# ==============================================================================
async def capturar_foto_camara() -> Optional[str]:
    """Solicita un fotograma JPEG puntual a la ESP32-CAM."""
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(URL_CAPTURA_CAM)
            resp.raise_for_status()
            ARCHIVO_FOTO.write_bytes(resp.content)
            return str(ARCHIVO_FOTO)
    except Exception as e:
        print(f"[ERROR CAM] No se pudo obtener /capture de {URL_CAPTURA_CAM}: {e}")
        return None


async def ejecutar_analisis_ia(ruta_audio: Optional[str] = None, origen: str = "Evento"):
    """Coordina la captura de imagen, la consulta a Gemini y el disparo de alertas."""
    global ultimo_analisis, analisis_en_curso

    ahora = asyncio.get_event_loop().time()
    if analisis_en_curso:
        print("[IA] Ya hay un análisis en curso, omitiendo duplicado.")
        return
    if (ahora - ultimo_analisis) < COOLDOWN_SEGUNDOS and origen != "Manual":
        print("[IA] En periodo de enfriamiento (cooldown), omitiendo llamada.")
        return

    analisis_en_curso = True
    ultimo_analisis = ahora
    await notificar_web({"tipo": "estado", "mensaje": f"Analizando ({origen}) con Gemini..."})

    try:
        ruta_foto = await capturar_foto_camara()
        if not ruta_foto and not ruta_audio:
            await notificar_web({"tipo": "estado", "mensaje": "Error: sin foto ni audio disponible."})
            return

        # Ejecutamos la llamada síncrona a Gemini en un hilo aparte para no bloquear WebSockets
        resultado = await asyncio.to_thread(
            evaluar_estado_bebe,
            cliente_gemini,
            ruta_foto,
            ruta_audio,
        )

        alerta = bool(resultado.get("peligro_postura") or resultado.get("llanto_detectado"))
        evento_alerta = {
            "tipo": "alerta",
            "origen": origen,
            "hora": datetime.now().strftime("%H:%M:%S"),
            "alerta_activa": alerta,
            "peligro_postura": resultado.get("peligro_postura", False),
            "llanto_detectado": resultado.get("llanto_detectado", False),
            "motivo": resultado.get("motivo", "Sin detalle."),
        }

        print(f"\n[GEMINI {evento_alerta['hora']}] {json.dumps(evento_alerta, ensure_ascii=False)}")
        await notificar_web(evento_alerta)

        # Si hay peligro o llanto, centramos/enfocamos automáticamente la cámara sobre la cuna
        if alerta:
            await enviar_angulo_servo(90)

    except Exception as e:
        print(f"[ERROR IA] {e}")
        await notificar_web({"tipo": "estado", "mensaje": f"Error en IA: {e}"})
    finally:
        analisis_en_curso = False


# ==============================================================================
# 4. ENDPOINTS HTTP Y WEBSOCKETS
# ==============================================================================
@app.get("/", response_class=HTMLResponse)
async def servir_dashboard():
    """Entrega la interfaz web inyectando automáticamente la URL de la ESP32-CAM."""
    html = (CARPETA_BASE / "index.html").read_text(encoding="utf-8")
    return html.replace("__URL_STREAM_CAM__", URL_STREAM_CAM)


@app.post("/audio")
async def recibir_audio_esp32(request: Request):
    """Recibe el clip WAV de 3 segundos enviado por el ESP32 DevKit y dispara el análisis."""
    datos_wav = await request.body()
    if len(datos_wav) < 100:
        return {"ok": False, "error": "Audio vacío"}

    ARCHIVO_AUDIO.write_bytes(datos_wav)
    print(f"[AUDIO] Recibidos {len(datos_wav)} bytes desde ESP32 DevKit.")

    # Lanzamos el análisis en segundo plano para responder rápido al ESP32
    asyncio.create_task(ejecutar_analisis_ia(str(ARCHIVO_AUDIO), origen="PIR / Audio"))
    return {"ok": True, "bytes": len(datos_wav)}


@app.websocket("/ws/esp32")
async def websocket_esp32(websocket: WebSocket):
    """Canal en tiempo real exclusivo para el ESP32 DevKit V1."""
    global ws_esp32
    await websocket.accept()
    ws_esp32 = websocket
    print("[WS] ESP32 DevKit V1 conectado.")
    await notificar_web({"tipo": "esp32_estado", "conectado": True})

    try:
        while True:
            mensaje = await websocket.receive_text()
            print(f"[ESP32 -> SERVER] {mensaje}")
            if "movimiento" in mensaje.lower():
                await notificar_web({
                    "tipo": "pir",
                    "hora": datetime.now().strftime("%H:%M:%S"),
                    "mensaje": "Movimiento detectado en la cuna (grabando audio...)",
                })
    except WebSocketDisconnect:
        ws_esp32 = None
        print("[WS] ESP32 DevKit V1 desconectado.")
        await notificar_web({"tipo": "esp32_estado", "conectado": False})


@app.websocket("/ws/web")
async def websocket_web(websocket: WebSocket):
    """Canal en tiempo real para el panel de monitoreo en el navegador."""
    await websocket.accept()
    clientes_web.add(websocket)
    await websocket.send_json({"tipo": "esp32_estado", "conectado": ws_esp32 is not None})

    try:
        while True:
            datos = await websocket.receive_json()
            comando = datos.get("comando")
            if comando == "servo":
                await enviar_angulo_servo(datos.get("angulo", 90))
            elif comando == "analizar_ahora":
                asyncio.create_task(ejecutar_analisis_ia(ruta_audio=None, origen="Manual"))
    except WebSocketDisconnect:
        clientes_web.discard(websocket)