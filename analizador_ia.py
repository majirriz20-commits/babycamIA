import os
import json
import mimetypes
os.chdir(r"C:\Users\Maria Jose\OneDrive\Documentos\La Salle\5to semestre\IOT\babycam")
from pathlib import Path
from typing import Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ==============================================================================
# 1. DEFINICIÓN DEL ESQUEMA JSON ESTRICTO (STRUCTURED OUTPUT)
# ==============================================================================
# Pydantic garantiza que Gemini devuelva exactamente estas 3 llaves y tipos,
# evitando respuestas en texto libre o bloques Markdown que rompan el servidor.
class EvaluacionBebe(BaseModel):
    peligro_postura: bool = Field(
        description=(
            "True si el bebé está boca abajo (decúbito prono), con la cara "
            "cubierta por cobijas/objetos, o en una postura riesgosa. "
            "False si está boca arriba, despejado, o si no se envió imagen."
        )
    )
    llanto_detectado: bool = Field(
        description=(
            "True si el audio corresponde claramente al llanto de un bebé. "
            "False si es ruido ambiental, silencio, música o voces adultas, "
            "o si no se envió audio."
        )
    )
    motivo: str = Field(
        description=(
            "Explicación breve y precisa en español (máximo 2 oraciones) "
            "detallando lo observado en la imagen y lo escuchado en el audio."
        )
    )


# ==============================================================================
# 2. INICIALIZACIÓN DEL CLIENTE GEMINI
# ==============================================================================
def crear_cliente_gemini() -> genai.Client:
    """Crea y valida el cliente oficial de google-genai leyendo la variable de entorno."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError(
            "No se encontró la variable de entorno GEMINI_API_KEY. "
            "Configúrala antes de ejecutar el script."
        )
    # Al llamar genai.Client() sin argumentos toma automáticamente GEMINI_API_KEY
    return genai.Client(api_key=api_key)


# ==============================================================================
# 3. FUNCIÓN MODULAR DE EVALUACIÓN MULTIMODAL (IMAGEN + AUDIO)
# ==============================================================================
def evaluar_estado_bebe(
    client: genai.Client,
    ruta_imagen: Optional[str] = None,
    ruta_audio: Optional[str] = None,
    modelo: str = "gemini-3.5-flash-lite",
) -> dict:
    """
    Envía una imagen y/o un fragmento de audio a Gemini para evaluar seguridad
    postural y detección de llanto. Devuelve un diccionario Python listo para JSON.
    """
    if not ruta_imagen and not ruta_audio:
        raise ValueError("Debes proporcionar al menos una ruta de imagen o una de audio.")

    # Lista de contenidos multimodales que se enviarán en una sola petición
    contenidos = []

    # Instrucción del sistema enfocada en precisión y cero falsas alarmas
    prompt_analisis = (
        "Eres un sistema de monitoreo de seguridad infantil para una cuna inteligente. "
        "Analiza con rigor los archivos adjuntos (imagen de la cuna y/o clip de audio):\n"
        "1. Postura (imagen): Marca 'peligro_postura' como true únicamente si ves un bebé "
        "(o muñeco de prueba escolar simulando un bebé) boca abajo (decúbito prono), "
        "con el rostro obstruido por cobijas/almohadas o en peligro de caída.\n"
        "2. Audio: Marca 'llanto_detectado' como true únicamente si el sonido corresponde "
        "a llanto o quejido fuerte de bebé; descarta ruido de ventilador, tráfico o golpes.\n"
        "3. Motivo: Explica brevemente qué detectaste en cada canal."
    )
    contenidos.append(prompt_analisis)

    # Cargar imagen en bytes si se proporcionó (ideal para fotogramas JPEG de la ESP32-CAM)
    if ruta_imagen:
        path_img = Path(ruta_imagen)
        if not path_img.exists():
            raise FileNotFoundError(f"Imagen no encontrada: {ruta_imagen}")
        mime_img, _ = mimetypes.guess_type(path_img)
        mime_img = mime_img or "image/jpeg"
        contenidos.append(
            types.Part.from_bytes(
                data=path_img.read_bytes(),
                mime_type=mime_img,
            )
        )

    # Cargar clip de audio en bytes si se proporcionó (ideal para clips WAV de 3-5s del INMP441)
    if ruta_audio:
        path_aud = Path(ruta_audio)
        if not path_aud.exists():
            raise FileNotFoundError(f"Audio no encontrado: {ruta_audio}")
        mime_aud, _ = mimetypes.guess_type(path_aud)
        mime_aud = mime_aud or "audio/wav"
        contenidos.append(
            types.Part.from_bytes(
                data=path_aud.read_bytes(),
                mime_type=mime_aud,
            )
        )

    # Llamada a la API forzando salida JSON estricta con baja temperatura (determinista)
    respuesta = client.models.generate_content(
        model=modelo,
        contents=contenidos,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=EvaluacionBebe,
            temperature=0.1,
        ),
    )

    # Parsear la respuesta JSON garantizada a diccionario Python
    return json.loads(respuesta.text)


# ==============================================================================
# 4. BLOQUE DE PRUEBA UNITARIA (FASE 1)
# ==============================================================================
if __name__ == "__main__":
    # Coloca una imagen y un audio de prueba en la misma carpeta antes de correrlo
    IMAGEN_PRUEBA = "prueba_bebe.jpg"
    AUDIO_PRUEBA = "prueba_llanto.wav"  # También acepta .mp3

    print("Iniciando prueba multimodal de BabyCam con Gemini 3.5 Flash-Lite...")
    cliente = crear_cliente_gemini()

    resultado = evaluar_estado_bebe(
        client=cliente,
        ruta_imagen=IMAGEN_PRUEBA,
        ruta_audio=AUDIO_PRUEBA,
    )

    # Imprimir JSON formateado para verificar el contrato de salida
    print("\n--- RESPUESTA JSON DE GEMINI ---")
    print(json.dumps(resultado, indent=2, ensure_ascii=False))

    # Simulación rápida de disparo de alerta
    if resultado["peligro_postura"] or resultado["llanto_detectado"]:
        print("\n[ALERTA DISPARADA] -> Enviar notificación WebSocket y enfocar Servo SG90.")
    else:
        print("\n[ESTADO NORMAL] -> Todo en orden en la cuna.")