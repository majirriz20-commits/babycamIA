#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WebSocketsClient.h>
#include <ESP32Servo.h>
#include <driver/i2s.h>

// ============================================================================
// 1. CONFIGURACIÓN DE RED (Usa la misma Wi-Fi 2.4 GHz y la IPv4 de tu laptop)
// ============================================================================
const char* WIFI_SSID   = "Totalplay-2.4G-c278";
const char* WIFI_PASS   = "7xJmsU98yCWDmDQf";
const char* SERVER_IP   = "192.168.100.8"; // <--- PON AQUÍ LA IPv4 DE TU LAPTOP
const uint16_t SERVER_PORT = 8000;

// ============================================================================
// 2. PINES FÍSICOS (Misma tabla verificada en Fase 2)
// ============================================================================
#define PIN_PIR      13
#define PIN_SERVO    18
#define I2S_WS       25
#define I2S_SCK      26
#define I2S_SD       33
#define I2S_PORT     I2S_NUM_0

// Audio WAV: 8 kHz, 16-bit mono, 3 segundos = 48,000 bytes (muy estable en RAM del ESP32)
#define SAMPLE_RATE     8000
#define SEGUNDOS_AUDIO  3
#define NUM_MUESTRAS    (SAMPLE_RATE * SEGUNDOS_AUDIO)
#define BYTES_PCM       (NUM_MUESTRAS * sizeof(int16_t))
#define TAMANO_WAV      (44 + BYTES_PCM)

// Umbral de sonido para disparar grabación sin PIR (ajusta si hay mucho ruido ambiente)
#define UMBRAL_SONIDO   900
#define COOLDOWN_MS     15000

Servo miServo;
WebSocketsClient webSocket;
uint8_t* bufferWav = nullptr;
unsigned long ultimoEnvioMs = 0;

// ============================================================================
// 3. CONFIGURACIÓN DEL BUS I2S (INMP441) Y CABECERA WAV
// ============================================================================
void iniciarMicrofonoI2S() {
  const i2s_config_t i2s_config = {
    .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate = SAMPLE_RATE,
    .bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format = I2S_CHANNEL_FMT_ONLY_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 4,
    .dma_buf_len = 256,
    .use_apll = false,
    .tx_desc_auto_clear = false,
    .fixed_mclk = 0
  };

  const i2s_pin_config_t pin_config = {
    .bck_io_num = I2S_SCK,
    .ws_io_num = I2S_WS,
    .data_out_num = I2S_PIN_NO_CHANGE,
    .data_in_num = I2S_SD
  };

  i2s_driver_install(I2S_PORT, &i2s_config, 0, NULL);
  i2s_set_pin(I2S_PORT, &pin_config);
  i2s_zero_dma_buffer(I2S_PORT);
}

void escribirCabeceraWAV(uint8_t* header, uint32_t dataSize) {
  uint32_t fileSize = dataSize + 36;
  uint32_t byteRate = SAMPLE_RATE * 2; // 16-bit mono = 2 bytes por muestra

  memcpy(header, "RIFF", 4);
  memcpy(header + 4, &fileSize, 4);
  memcpy(header + 8, "WAVEfmt ", 8);
  uint32_t fmtSize = 16;   memcpy(header + 16, &fmtSize, 4);
  uint16_t audioFmt = 1;   memcpy(header + 20, &audioFmt, 2); // PCM
  uint16_t canales = 1;    memcpy(header + 22, &canales, 2);
  uint32_t sr = SAMPLE_RATE; memcpy(header + 24, &sr, 4);
  memcpy(header + 28, &byteRate, 4);
  uint16_t blockAlign = 2; memcpy(header + 32, &blockAlign, 2);
  uint16_t bits = 16;      memcpy(header + 34, &bits, 2);
  memcpy(header + 36, "data", 4);
  memcpy(header + 40, &dataSize, 4);
}

// ============================================================================
// 4. GRABAR 3 SEGUNDOS DE AUDIO Y ENVIARLO POR HTTP POST AL SERVIDOR PYTHON
// ============================================================================
void grabarYEnviarAudio() {
  if (!bufferWav) return;

  Serial.println("[AUDIO] Grabando 3 segundos desde INMP441...");
  escribirCabeceraWAV(bufferWav, BYTES_PCM);
  int16_t* pcmOut = (int16_t*)(bufferWav + 44);

  int32_t bloqueI2S[256];
  size_t muestrasGuardadas = 0;

  while (muestrasGuardadas < NUM_MUESTRAS) {
    size_t bytesLeidos = 0;
    i2s_read(I2S_PORT, bloqueI2S, sizeof(bloqueI2S), &bytesLeidos, portMAX_DELAY);
    size_t leidas = bytesLeidos / sizeof(int32_t);

    for (size_t i = 0; i < leidas && muestrasGuardadas < NUM_MUESTRAS; i++) {
      int32_t val = bloqueI2S[i] >> 14; // Escala de 32 bits a rango 16 bits
      if (val > 32767) val = 32767;
      if (val < -32768) val = -32768;
      pcmOut[muestrasGuardadas++] = (int16_t)val;
    }
  }

  Serial.println("[HTTP] Enviando clip WAV al servidor Python...");
  HTTPClient http;
  String url = String("http://") + SERVER_IP + ":" + SERVER_PORT + "/audio";
  http.begin(url);
  http.addHeader("Content-Type", "audio/wav");
  int codigo = http.POST(bufferWav, TAMANO_WAV);

  if (codigo > 0) {
    Serial.printf("[OK] Audio enviado. Respuesta HTTP: %d\n", codigo);
  } else {
    Serial.printf("[ERROR HTTP] %s\n", http.errorToString(codigo).c_str());
  }
  http.end();
}

// ============================================================================
// 5. EVENTOS WEBSOCKET (RECIBE ÓRDENES PARA EL SERVO SG90)
// ============================================================================
void onWebSocketEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:
      Serial.println("[WS] Conectado al servidor Python!");
      break;
    case WStype_DISCONNECTED:
      Serial.println("[WS] Desconectado del servidor. Reintentando...");
      break;
    case WStype_TEXT: {
      String msg = String((char*)payload);
      Serial.println("[SERVER -> ESP32] " + msg);
      if (msg.startsWith("SERVO:")) {
        int angulo = constrain(msg.substring(6).toInt(), 0, 180);
        miServo.write(angulo);
        Serial.printf("[SERVO] Girado a %d grados.\n", angulo);
      }
      break;
    }
    default:
      break;
  }
}

// ============================================================================
// 6. SETUP Y LOOP PRINCIPAL
// ============================================================================
void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("\n=== INICIANDO NODO SENSORES BABYCAM ===");

  pinMode(PIN_PIR, INPUT);

  miServo.setPeriodHertz(50);
  miServo.attach(PIN_SERVO, 500, 2400);
  miServo.write(90);

  bufferWav = (uint8_t*)malloc(TAMANO_WAV);
  if (!bufferWav) {
    Serial.println("[ERROR] Sin memoria RAM suficiente para buffer WAV.");
  }

  iniciarMicrofonoI2S();

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Conectando a Wi-Fi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(400);
    Serial.print(".");
  }
  Serial.print("\n[OK] Wi-Fi listo. IP ESP32 DevKit: ");
  Serial.println(WiFi.localIP());

  webSocket.begin(SERVER_IP, SERVER_PORT, "/ws/esp32");
  webSocket.onEvent(onWebSocketEvent);
  webSocket.setReconnectInterval(5000);
}

void loop() {
  webSocket.loop();

  // Lectura rápida del nivel de sonido ambiental
  int32_t muestraRapida[128];
  size_t bytesLeidos = 0;
  i2s_read(I2S_PORT, muestraRapida, sizeof(muestraRapida), &bytesLeidos, 50);

  long suma = 0;
  int n = bytesLeidos / sizeof(int32_t);
  for (int i = 0; i < n; i++) {
    suma += abs(muestraRapida[i] >> 14);
  }
  int nivelAudio = (n > 0) ? (suma / n) : 0;
  bool hayMovimiento = (digitalRead(PIN_PIR) == HIGH);

  // Si hay movimiento o sonido fuerte (respetando cooldown), avisamos y mandamos WAV
  if ((hayMovimiento || nivelAudio > UMBRAL_SONIDO) && (millis() - ultimoEnvioMs > COOLDOWN_MS)) {
    ultimoEnvioMs = millis();
    String motivo = hayMovimiento ? "movimiento" : "sonido_fuerte";
    Serial.printf("[DISPARO] Detectado: %s (Audio: %d)\n", motivo.c_str(), nivelAudio);

    webSocket.sendTXT("{\"evento\":\"" + motivo + "\"}");
    grabarYEnviarAudio();
  }
}