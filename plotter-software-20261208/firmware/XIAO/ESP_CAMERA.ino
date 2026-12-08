// ESP32-S3 camera node. It has NO motor, GRBL, arbitrary GPIO or code-execution API.
// LAN only: do not expose these unauthenticated development endpoints to the Internet.
#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WebSocketsServer.h>
#include "esp_camera.h"
#include "esp_http_server.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "board_pins.h"
#include "camera_frame.h"
#include "camera_focus.h"
#include "camera_audio.h"
#include <atomic>

#if __has_include("secrets.h")
#include "secrets.h"  // define WIFI_SSID and WIFI_PASSWORD locally
#else
#define WIFI_SSID ""
#define WIFI_PASSWORD ""
#endif

WebSocketsServer telemetry(82);
SemaphoreHandle_t cameraMutex;
httpd_handle_t apiServer = nullptr, streamServer = nullptr;
bool cameraReady = false;
CameraFocus focus;
CameraAudio microphone;
SemaphoreHandle_t audioMutex;
std::atomic<uint32_t> frameNumber{0};
std::atomic<uint32_t> streamCaptureMs{0}, streamSendMs{0}, streamMissed{0}, streamBytes{0};
std::atomic<bool> stillPending{false};
std::atomic<framesize_t> previewSize{FRAMESIZE_HD};
int cameraBuffers = 0;
// QSXGA is the largest mode verified on this XIAO/OV5640 DVP connection.
constexpr framesize_t fullSize = FRAMESIZE_QSXGA;
constexpr int fullWidth = 2560, fullHeight = 1920;
constexpr char hostname[] = "plotter-camera";
String wifiName, wifiPassword;
bool mdnsReady = false;
std::atomic<int> focusStatus{-1};
std::atomic<bool> focusContinuous{false};

void updateFocusState(sensor_t *sensor) {
  focusStatus.store(focus.status(sensor));
  focusContinuous.store(focus.continuous);
}

bool validPins() {
  if (!PINMAP_VERIFIED) return false;
  if (CAM_RESET < -1 || CAM_RESET > 48 || CAM_PWDN < -1 || CAM_PWDN > 48) return false;
  const int pins[] = {CAM_D0, CAM_D1, CAM_D2, CAM_D3, CAM_D4, CAM_D5, CAM_D6,
    CAM_D7, CAM_XCLK, CAM_PCLK, CAM_VSYNC, CAM_HREF, CAM_SDA, CAM_SCL};
  for (size_t i = 0; i < sizeof(pins)/sizeof(pins[0]); ++i) {
    if (pins[i] < 0 || pins[i] > 48) return false;
    for (size_t j = 0; j < i; ++j) if (pins[i] == pins[j]) return false;
    if (CAM_RESET >= 0 && pins[i] == CAM_RESET) return false;
    if (CAM_PWDN >= 0 && pins[i] == CAM_PWDN) return false;
  }
  return CAM_RESET < 0 || CAM_PWDN < 0 || CAM_RESET != CAM_PWDN;
}

bool setFrameSize(sensor_t *sensor, framesize_t size) {
  if (sensor->set_framesize(sensor, size) != 0) return false;
  // Keep the OV5640 JPEG scaler active at native size. The driver otherwise
  // disables it when the requested rectangle is already the full sensor.
  return size != fullSize || sensor->set_reg(sensor, 0x5001, 0x20, 0x20) == 0;
}

bool getShot(Shot &shot, bool scan, int64_t requestedAt = 0, framesize_t preview = FRAMESIZE_INVALID) {
  shot.length = 0;
  if (!cameraReady || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(7000)) != pdTRUE) return false;
  sensor_t *sensor = esp_camera_sensor_get();
  if (!sensor) {
    xSemaphoreGive(cameraMutex);
    return false;
  }
  framesize_t previous = sensor->status.framesize;
  framesize_t target = scan ? fullSize : (preview == FRAMESIZE_INVALID ? previous : preview);
  bool switched = target != previous;
  bool ok = !switched || setFrameSize(sensor, target);
  const int oldQuality = sensor->status.quality;
  if (scan && ok) {
    ok = sensor->set_quality(sensor, 22) == 0 && focus.lock(sensor);
    updateFocusState(sensor);
  }
  if (scan || switched) requestedAt = esp_timer_get_time();
  camera_fb_t *frame = nullptr;
  // The continuous driver can still have frames from before a size/focus change.
  for (int attempt = 0; ok && attempt < (requestedAt > 0 ? 5 : 2); ++attempt) {
    frame = esp_camera_fb_get();
    if (!frame) break;
    const int64_t frameStart = static_cast<int64_t>(frame->timestamp.tv_sec) * 1000000 + frame->timestamp.tv_usec;
    if (frameStart >= requestedAt && frame->format == PIXFORMAT_JPEG && frame->len > 0 && frame->len <= 8000000 &&
        frame->width == resolution[target].width && frame->height == resolution[target].height) {
      break;
    }
    esp_camera_fb_return(frame);
    frame = nullptr;
  }
  if (frame && shot.reserve(frame->len)) {
    memcpy(shot.data, frame->buf, frame->len);
    shot.length = frame->len;
    shot.number = ++frameNumber;
    shot.width = frame->width;
    shot.height = frame->height;
    shot.focus = focusStatus.load();
    shot.capturedAtUs = static_cast<uint64_t>(frame->timestamp.tv_sec) * 1000000 + frame->timestamp.tv_usec;
  }
  if (frame) esp_camera_fb_return(frame);
  if (scan && switched && !setFrameSize(sensor, previous)) {
    Serial.println("Failed to restore preview size");
  }
  if (scan && sensor->status.quality != oldQuality) sensor->set_quality(sensor, oldQuality);
  xSemaphoreGive(cameraMutex);
  return shot.length != 0;
}

bool sdAudioBusy();
#include "camera_scan_storage.h"
#include "camera_audio_storage.h"

String statusJson() {
  char result[896];
  // These are camera diagnostics, NOT measured carriage coordinates.
  snprintf(result, sizeof(result), "{\"type\":\"camera_status\",\"api_version\":3,\"firmware\":\"JD-CAM/3-AF\","
    "\"sensor\":\"OV5640\",\"hostname\":\"plotter-camera\",\"scan_width\":%d,\"scan_height\":%d,"
    "\"uptime_ms\":%lu,\"rssi_dbm\":%d,\"free_psram\":%u,\"camera_ready\":%s,\"frames\":%lu,"
    "\"autofocus_ready\":%s,\"focus_status\":%d,\"focus_continuous\":%s,\"preview_framesize\":%d,"
    "\"microphone\":true,\"audio_rate\":16000,\"audio_recording\":%s,"
    "\"video_buffers\":%d,\"video_capture_ms\":%lu,\"video_send_ms\":%lu,"
    "\"video_frame_bytes\":%lu,\"video_missed\":%lu,\"scan_sd_api\":1,\"scan_sd_ready\":%s,\"audio_sd_api\":1}",
    fullWidth, fullHeight, static_cast<unsigned long>(millis()), WiFi.RSSI(), ESP.getFreePsram(),
    cameraReady ? "true" : "false", static_cast<unsigned long>(frameNumber.load()),
    focus.ready ? "true" : "false", focusStatus.load(), focusContinuous.load() ? "true" : "false",
    static_cast<int>(previewSize.load()), (microphone.recording.load() || sdAudioBusy()) ? "true" : "false", cameraBuffers,
    static_cast<unsigned long>(streamCaptureMs.load()), static_cast<unsigned long>(streamSendMs.load()),
    static_cast<unsigned long>(streamBytes.load()), static_cast<unsigned long>(streamMissed.load()),
    scanCardMounted.load() ? "true" : "false");
  return String(result);
}

esp_err_t statusHandler(httpd_req_t *req) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  String data = statusJson();
  return httpd_resp_send(req, data.c_str(), data.length());
}

esp_err_t captureHandler(httpd_req_t *req) {
  if (scanIsRecording()) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Scan recording in progress");
  // scan=1 locks focus and requests a fresh QSXGA still; preview is restored.
  char query[64] = {}, flag[8] = {};
  bool scan = httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
    httpd_query_key_value(query, "scan", flag, sizeof(flag)) == ESP_OK && strcmp(flag, "1") == 0;
  int64_t requestedAt = esp_timer_get_time();
  Shot shot;
  stillPending.store(true);
  bool captured = getShot(shot, scan, requestedAt);
  stillPending.store(false);
  if (!captured) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Camera capture failed");
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "X-Camera-API", "3");
  char width[12], height[12], focused[12];
  snprintf(width, sizeof(width), "%d", shot.width);
  snprintf(height, sizeof(height), "%d", shot.height);
  snprintf(focused, sizeof(focused), "%d", shot.focus);
  httpd_resp_set_hdr(req, "X-Image-Width", width);
  httpd_resp_set_hdr(req, "X-Image-Height", height);
  httpd_resp_set_hdr(req, "X-Focus-Status", focused);
  char number[24];
  snprintf(number, sizeof(number), "%lu", static_cast<unsigned long>(shot.number));
  httpd_resp_set_hdr(req, "X-Frame-Number", number);
  return httpd_resp_send(req, reinterpret_cast<const char *>(shot.data), shot.length);
}

esp_err_t streamHandler(httpd_req_t *req) {
  if (scanIsRecording()) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Scan recording in progress");
  char query[64] = {}, flag[8] = {};
  httpd_req_get_url_query_str(req, query, sizeof(query));
  httpd_query_key_value(query, "full", flag, sizeof(flag));
  const auto requested = strcmp(flag, "1") == 0 ? fullSize :
    strcmp(flag, "qsxga") == 0 ? FRAMESIZE_QSXGA : FRAMESIZE_INVALID;
  if (httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=plotter-frame") != ESP_OK) return ESP_FAIL;
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  Shot shot;
  int misses = 0;
  while (WiFi.status() == WL_CONNECTED && !scanIsRecording()) {
    if (stillPending.load()) {
      vTaskDelay(pdMS_TO_TICKS(25));
      continue;
    }
    const uint32_t captureStarted = millis();
    if (!getShot(shot, false, 0, requested == FRAMESIZE_INVALID ? previewSize.load() : requested)) {
      ++streamMissed;
      if (++misses >= 2) return ESP_FAIL;
      vTaskDelay(1);
      continue;
    }
    misses = 0;
    streamCaptureMs.store(millis() - captureStarted);
    streamBytes.store(shot.length);
    char header[160];
    int length = snprintf(header, sizeof(header), "\r\n--plotter-frame\r\nContent-Type: image/jpeg\r\n"
      "Content-Length: %u\r\nX-Frame-Number: %lu\r\n\r\n", static_cast<unsigned>(shot.length),
      static_cast<unsigned long>(shot.number));
    const uint32_t sendStarted = millis();
    if (httpd_resp_send_chunk(req, header, length) != ESP_OK ||
        httpd_resp_send_chunk(req, reinterpret_cast<const char *>(shot.data), shot.length) != ESP_OK) return ESP_FAIL;
    streamSendMs.store(millis() - sendStarted);
    vTaskDelay(1);
  }
  return ESP_FAIL;
}

esp_err_t controlHandler(httpd_req_t *req) {
  if (scanIsRecording()) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Scan recording in progress");
  char query[128] = {}, name[32] = {}, raw[16] = {};
  if (httpd_req_get_url_query_str(req, query, sizeof(query)) != ESP_OK ||
      httpd_query_key_value(query, "var", name, sizeof(name)) != ESP_OK ||
      httpd_query_key_value(query, "val", raw, sizeof(raw)) != ESP_OK)
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "var and val required");
  char *end;
  long value = strtol(raw, &end, 10);
  if (!raw[0] || *end || value < -2 || value > 63)
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid value");
  if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(5000)) != pdTRUE)
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Camera busy");
  sensor_t *s = esp_camera_sensor_get();
  int result = -1;
  if (!strcmp(name, "framesize") &&
      (value == FRAMESIZE_HD || value == FRAMESIZE_FHD || value == FRAMESIZE_QSXGA || value == fullSize)) {
    auto size = static_cast<framesize_t>(value);
    result = setFrameSize(s, size) ? 0 : -1;
    if (result == 0) previewSize.store(size);
  }
  else if (!strcmp(name, "quality") && value >= 5 && value <= 40) result = s->set_quality(s, value);
  else if (!strcmp(name, "focus") && value == 1) result = focus.start(s, false) ? 0 : -1;
  else if (!strcmp(name, "autofocus") && (value == 0 || value == 1)) {
    result = (value ? focus.start(s, true) : focus.lock(s)) ? 0 : -1;
  }
  else if (value >= -2 && value <= 2 && !strcmp(name, "brightness")) result = s->set_brightness(s, value);
  else if (value >= -2 && value <= 2 && !strcmp(name, "contrast")) result = s->set_contrast(s, value);
  else if (value >= -2 && value <= 2 && !strcmp(name, "saturation")) result = s->set_saturation(s, value);
  else if (value == 0 || value == 1) {
    if (!strcmp(name, "awb")) result = s->set_whitebal(s, value);
    else if (!strcmp(name, "awb_gain")) result = s->set_awb_gain(s, value);
    else if (!strcmp(name, "aec")) result = s->set_exposure_ctrl(s, value);
    else if (!strcmp(name, "aec2")) result = s->set_aec2(s, value);
    else if (!strcmp(name, "agc")) result = s->set_gain_ctrl(s, value);
    else if (!strcmp(name, "hmirror")) result = s->set_hmirror(s, value);
    else if (!strcmp(name, "vflip")) result = s->set_vflip(s, value);
  }
  updateFocusState(s);
  xSemaphoreGive(cameraMutex);
  if (result != 0) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Unknown/unsupported camera setting");
  return httpd_resp_send(req, "OK", 2);
}

bool addHandler(httpd_handle_t server, const char *uri, esp_err_t (*handler)(httpd_req_t *), httpd_method_t method = HTTP_GET) {
  httpd_uri_t entry = {};
  entry.uri = uri; entry.method = method; entry.handler = handler;
  return httpd_register_uri_handler(server, &entry) == ESP_OK;
}

esp_err_t audioHandler(httpd_req_t *req) {
  if (sdAudioBusy()) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Microphone is recording to microSD");
  if (xSemaphoreTake(audioMutex, pdMS_TO_TICKS(200)) != pdTRUE)
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Microphone busy");
  esp_err_t result;
  if (!strcmp(req->uri, "/audio/start")) {
    bool ok = microphone.start();
    char response[96];
    snprintf(response, sizeof(response), "{\"id\":%lu,\"recording\":%s}",
             static_cast<unsigned long>(microphone.id), ok ? "true" : "false");
    httpd_resp_set_type(req, "application/json");
    result = httpd_resp_send(req, response, HTTPD_RESP_USE_STRLEN);
  } else if (!strcmp(req->uri, "/audio/status")) {
    char response[160];
    snprintf(response, sizeof(response), "{\"id\":%lu,\"recording\":%s,\"bytes\":%u,\"level\":%d}",
             static_cast<unsigned long>(microphone.id), microphone.recording.load() ? "true" : "false",
             static_cast<unsigned>(microphone.used.load()), microphone.level.load());
    httpd_resp_set_type(req, "application/json");
    result = httpd_resp_send(req, response, HTTPD_RESP_USE_STRLEN);
  } else if (!strcmp(req->uri, "/audio/stop")) {
    bool ok = microphone.stop();
    size_t length = ok ? microphone.wav() : 0;
    if (length) {
      httpd_resp_set_type(req, "audio/wav");
      result = httpd_resp_send(req, reinterpret_cast<char *>(microphone.buffer), length);
    } else {
      result = httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Recording failed or too short");
    }
    microphone.release();
  } else {
    microphone.stop();
    microphone.release();
    result = httpd_resp_send(req, "OK", 2);
  }
  xSemaphoreGive(audioMutex);
  return result;
}

void beginNetwork() {
  WiFi.disconnect();
  if (wifiName.length()) WiFi.begin(wifiName.c_str(), wifiPassword.c_str());
  else Serial.println("Set Wi-Fi over USB with CONFIGURE_XIAO_WIFI.py");
}

void usbCommand(const String &line) {
  if (line.startsWith("PLOTTER_MIC")) {
    if (sdAudioBusy()) { Serial.println("PLOTTER_MIC_ERROR busy"); return; }
    if (xSemaphoreTake(audioMutex, pdMS_TO_TICKS(200)) != pdTRUE) {
      Serial.println("PLOTTER_MIC_ERROR busy");
      return;
    }
    if (line == "PLOTTER_MIC_START") {
      const bool ok = microphone.start();
      Serial.printf("PLOTTER_MIC %s %lu\n", ok ? "recording" : "error",
                    static_cast<unsigned long>(microphone.id));
    } else if (line == "PLOTTER_MIC?") {
      Serial.printf("PLOTTER_MIC_STATUS %lu %d %u %d\n", static_cast<unsigned long>(microphone.id),
                    microphone.recording.load(), static_cast<unsigned>(microphone.used.load()),
                    microphone.level.load());
    } else if (line == "PLOTTER_MIC_STOP") {
      const bool ok = microphone.stop();
      size_t length = ok ? microphone.wav() : 0;
      if (length) {
        Serial.printf("PLOTTER_WAV %u\n", static_cast<unsigned>(length));
        Serial.write(microphone.buffer, length);
      } else Serial.println("PLOTTER_MIC_ERROR recording");
      microphone.release();
    } else if (line == "PLOTTER_MIC_CANCEL") {
      microphone.stop();
      microphone.release();
      Serial.println("PLOTTER_MIC cancelled");
    } else Serial.println("PLOTTER_MIC_ERROR command");
    xSemaphoreGive(audioMutex);
    return;
  }
  if (line == "PLOTTER_STATUS?") {
    Serial.println(statusJson());
    return;
  }
  if (line == "PLOTTER_AF?" || line == "PLOTTER_AF_SINGLE" || line == "PLOTTER_AF_AUTO") {
    if (!cameraReady || scanIsRecording() || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(5000)) != pdTRUE) {
      Serial.println("PLOTTER_AF error");
      return;
    }
    sensor_t *sensor = esp_camera_sensor_get();
    bool ok = true;
    if (line != "PLOTTER_AF?") ok = focus.start(sensor, line == "PLOTTER_AF_AUTO");
    updateFocusState(sensor);
    Serial.printf("PLOTTER_AF %s %d\n", ok && focus.ready ? "ready" : "error", focus.status(sensor));
    xSemaphoreGive(cameraMutex);
    return;
  }
  if (line == "PLOTTER_CAMERA?") {
    Serial.printf("PLOTTER_CAMERA 2 %s %s\n", cameraReady ? "ready" : "camera-error",
                  WiFi.localIP().toString().c_str());
    return;
  }
  if (line == "PLOTTER_FRAME" || line == "PLOTTER_FRAME_5MP") {
    Shot shot;
    const auto size = line == "PLOTTER_FRAME_5MP" ? fullSize : previewSize.load();
    if (scanIsRecording() || !getShot(shot, false, 0, size)) {
      Serial.println("PLOTTER_FRAME_ERROR");
      return;
    }
    Serial.printf("PLOTTER_JPEG %u\n", static_cast<unsigned>(shot.length));
    Serial.write(shot.data, shot.length);
    return;
  }
  if (!line.startsWith("PLOTTER_WIFI\t")) return;
  int split = line.indexOf('\t', 13);
  String name = split < 0 ? "" : line.substring(13, split);
  String password = split < 0 ? "" : line.substring(split + 1);
  if (!name.length() || name.length() > 32 ||
      (password.length() && (password.length() < 8 || password.length() > 63))) {
    Serial.println("WIFI_ERROR invalid SSID or password length");
    return;
  }
  // One NVS value keeps the SSID and password together if power is interrupted.
  Preferences storage;
  if (!storage.begin("plotter-camera") ||
      !storage.putString("wifi", name + "\t" + password)) {
    Serial.println("WIFI_ERROR could not save settings");
    return;
  }
  wifiName = name;
  wifiPassword = password;
  beginNetwork();
  Serial.println("WIFI_SAVED");
}

void setup() {
  Serial.begin(115200);
  if (!validPins()) {
    Serial.println("NOT CONFIGURED: verify exact board/camera pinmap in board_pins.h first. No camera GPIOs initialised.");
    return;
  }
  if (!psramFound() || ESP.getPsramSize() < 8 * 1024 * 1024) {
    Serial.println("8 MB PSRAM required. Enable correct PSRAM mode for your board.");
    return;
  }
  cameraMutex = xSemaphoreCreateMutex();
  audioMutex = xSemaphoreCreateMutex();
  scanMediaMutex = xSemaphoreCreateMutex();
  if (!cameraMutex || !audioMutex || !scanMediaMutex) return;
  camera_config_t config = {};
  config.pin_d0 = CAM_D0; config.pin_d1 = CAM_D1; config.pin_d2 = CAM_D2; config.pin_d3 = CAM_D3;
  config.pin_d4 = CAM_D4; config.pin_d5 = CAM_D5; config.pin_d6 = CAM_D6; config.pin_d7 = CAM_D7;
  config.pin_xclk = CAM_XCLK; config.pin_pclk = CAM_PCLK; config.pin_vsync = CAM_VSYNC;
  config.pin_href = CAM_HREF; config.pin_sccb_sda = CAM_SDA; config.pin_sccb_scl = CAM_SCL;
  config.pin_pwdn = CAM_PWDN; config.pin_reset = CAM_RESET;
  config.xclk_freq_hz = 20000000;
  config.ledc_timer = LEDC_TIMER_0; config.ledc_channel = LEDC_CHANNEL_0;
  config.pixel_format = PIXFORMAT_JPEG;
  config.frame_size = fullSize; // Allocate buffers for the largest JPEG capture.
  config.jpeg_quality = 22; config.fb_count = 2;
  config.fb_location = CAMERA_FB_IN_PSRAM; config.grab_mode = CAMERA_GRAB_LATEST;
  if (esp_camera_init(&config) != ESP_OK) {
    esp_camera_deinit();
    config.fb_count = 1;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
    if (esp_camera_init(&config) != ESP_OK) { Serial.println("Camera initialisation failed"); return; }
  }
  cameraBuffers = config.fb_count;
  sensor_t *sensor = esp_camera_sensor_get();
  if (!sensor || sensor->id.PID != OV5640_PID) {
    Serial.println("This build expects OV5640. Check your exact module.");
    esp_camera_deinit();
    return;
  }
  if (sensor->set_framesize(sensor, previewSize.load()) != 0) {
    Serial.println("Preview resolution setup failed");
    esp_camera_deinit();
    return;
  }
  sensor->set_hmirror(sensor, 1);
  cameraReady = true;
  if (focus.begin(sensor)) Serial.println("Autofocus initialised: continuous");
  else Serial.println("Autofocus initialisation failed; image capture remains available");
  updateFocusState(sensor);
  Serial.println(mountScanCard() ? "Scan microSD ready" : "No scan microSD mounted");
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(hostname);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);
  Preferences storage;
  if (storage.begin("plotter-camera", true)) {
    const String saved = storage.getString("wifi", "");
    int split = saved.indexOf('\t');
    if (split > 0) {
      wifiName = saved.substring(0, split);
      wifiPassword = saved.substring(split + 1);
    }
    storage.end();
  }
  if (!wifiName.length()) { wifiName = WIFI_SSID; wifiPassword = WIFI_PASSWORD; }
  beginNetwork();
  httpd_config_t server = HTTPD_DEFAULT_CONFIG();
  server.server_port = 80; server.stack_size = 8192; server.send_wait_timeout = 3; server.max_uri_handlers = 14;
  if (httpd_start(&apiServer, &server) == ESP_OK) {
    addHandler(apiServer, "/capture", captureHandler);
    addHandler(apiServer, "/status", statusHandler);
    addHandler(apiServer, "/control", controlHandler);
    addHandler(apiServer, "/scan/start", scanStartHandler, HTTP_POST);
    addHandler(apiServer, "/scan/stop", scanStopHandler, HTTP_POST);
    addHandler(apiServer, "/scan/state", scanStatusHandler);
    addHandler(apiServer, "/audio/status", audioHandler);
    addHandler(apiServer, "/audio/card", cardAudioHandler);
    addHandler(apiServer, "/audio/card", cardAudioHandler, HTTP_POST);
    for (const char *uri : {"/audio/start", "/audio/stop", "/audio/cancel"}) {
      httpd_uri_t entry = {};
      entry.uri = uri; entry.method = HTTP_POST; entry.handler = audioHandler;
      httpd_register_uri_handler(apiServer, &entry);
    }
  }
  server.server_port = 81; server.ctrl_port += 1;
  if (httpd_start(&streamServer, &server) == ESP_OK) {
    addHandler(streamServer, "/stream", streamHandler);
    addHandler(streamServer, "/scan/file", scanDownloadHandler);
  }
  // An open MJPEG stream must not block scan transfers on the same HTTP task.
  httpd_handle_t transferServer = nullptr;
  server.server_port = scanTransferPort;
  server.ctrl_port += 1;
  server.max_open_sockets = 2;
  server.max_uri_handlers = 3;
  if (httpd_start(&transferServer, &server) == ESP_OK) {
    const bool ready = addHandler(transferServer, "/scan/file", scanDownloadHandler) &&
                       addHandler(transferServer, "/scan/index", scanIndexHandler) &&
                       addHandler(transferServer, "/scan/frames", scanFramesHandler, HTTP_POST);
    if (!ready) httpd_stop(transferServer);
    scanTransferReady.store(ready);
  }
  telemetry.begin();
  telemetry.onEvent([](uint8_t client, WStype_t type, uint8_t *payload, size_t length) {
    // The only accepted WS command is read-only status; arbitrary data is not executed.
    if (type == WStype_CONNECTED || (type == WStype_TEXT && length == 10 && !memcmp(payload, "get_status", 10))) {
      String data = statusJson();
      telemetry.sendTXT(client, data);
    }
  });
  Serial.println("HTTP capture/status/control :80; MJPEG :81/stream; WebSocket :82/");
}

void loop() {
  static String command;
  static bool discardLine = false;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n') {
      if (!discardLine) usbCommand(command);
      command = "";
      discardLine = false;
    } else if (ch != '\r' && !discardLine) {
      if (command.length() < 120) command += ch;
      else discardLine = true;
    }
  }
  if (!cameraReady) { delay(100); return; }
  static bool connected = false;
  static uint32_t networkTick = 0;
  static uint32_t lastRetry = 0;
  if (millis() - networkTick >= 1000) {
    networkTick = millis();
    bool online = WiFi.status() == WL_CONNECTED;
    if (online && !connected) {
      Serial.print("Camera IP: "); Serial.println(WiFi.localIP());
    }
    if (online && !mdnsReady) {
      mdnsReady = MDNS.begin(hostname);
      if (mdnsReady) MDNS.addService("http", "tcp", 80);
    } else if (!online && mdnsReady) {
      MDNS.end();
      mdnsReady = false;
    }
    if (!online && wifiName.length() && millis() - lastRetry >= 15000) {
      lastRetry = millis();
      WiFi.reconnect();
    }
    connected = online;
  }
  telemetry.loop();
  static uint32_t lastFocusPoll = 0;
  if (millis() - lastFocusPoll >= 500 && xSemaphoreTake(cameraMutex, 0) == pdTRUE) {
    lastFocusPoll = millis();
    updateFocusState(esp_camera_sensor_get());
    xSemaphoreGive(cameraMutex);
  }
  static uint32_t lastStatus = 0;
  if (millis() - lastStatus >= 1000) {
    lastStatus = millis();
    String data = statusJson();
    telemetry.broadcastTXT(data);
  }
  delay(2);
}
