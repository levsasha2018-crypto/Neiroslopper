#pragma once

enum CardAudioState { AudioIdle, AudioCapturing, AudioReady, AudioCancelled, AudioError };
constexpr uint32_t audioFileLimit = CameraAudio::capacity + 44;
std::atomic<CardAudioState> cardAudioState{AudioIdle};
std::atomic<uint32_t> cardAudioId{0}, cardAudioBytes{0};
std::atomic<bool> cardAudioDiscard{false};

bool sdAudioBusy() { return cardAudioState.load() == AudioCapturing; }

void audioPath(char *path, uint32_t id, const char *suffix) {
  snprintf(path, 32, "/PLOTTER/VOICE/%08lx.%s", static_cast<unsigned long>(id), suffix);
}

void finishCardAudio(CameraAudio &audio) {
  CardAudioState state = AudioError;
  const size_t length = !audio.failed && audio.used.load() >= CameraAudio::rate / 2 ? audio.wav() : 0;
  if (length && !cardAudioDiscard.load() && xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(3500)) == pdTRUE) {
    char pending[32], complete[32];
    audioPath(pending, cardAudioId.load(), "TMP");
    audioPath(complete, cardAudioId.load(), "WAV");
    File file = SD.open(pending, FILE_WRITE);
    const bool saved = file && file.write(audio.buffer, length) == length;
    file.flush();
    file.close();
    if (cardAudioDiscard.load()) {
      SD.remove(pending);
    } else if (saved && SD.rename(pending, complete)) {
      cardAudioBytes.store(length);
      state = AudioReady;
    }
    xSemaphoreGive(scanMediaMutex);
  }
  audio.release();
  cardAudioState.store(cardAudioDiscard.load() ? AudioCancelled : state);
}

esp_err_t cardAudioReply(httpd_req_t *req, uint32_t id, const char *state, uint32_t length = 0) {
  char json[148];
  snprintf(json, sizeof(json), "{\"id\":\"%08lx\",\"state\":\"%s\",\"bytes\":%lu,\"level\":%d}",
           static_cast<unsigned long>(id), state, static_cast<unsigned long>(length),
           id == cardAudioId.load() && sdAudioBusy() ? microphone.level.load() : 0);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_sendstr(req, json);
}

esp_err_t cardAudioStatus(httpd_req_t *req, uint32_t id) {
  if (id == cardAudioId.load()) {
    switch (cardAudioState.load()) {
      case AudioCapturing:
        return cardAudioReply(req, id, microphone.recording.load() && !microphone.stopping.load() ? "recording" : "saving");
      case AudioReady: return cardAudioReply(req, id, "ready", cardAudioBytes.load());
      case AudioCancelled: return cardAudioReply(req, id, "cancelled");
      case AudioError: return cardAudioReply(req, id, "error");
      default: break;
    }
  }
  if (xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(40)) != pdTRUE) return cardAudioReply(req, id, "busy");
  char path[32];
  audioPath(path, id, "WAV");
  File file = scanCardMounted.load() ? SD.open(path, FILE_READ) : File();
  const uint32_t size = file ? file.size() : 0;
  file.close();
  xSemaphoreGive(scanMediaMutex);
  return cardAudioReply(req, id, size ? "ready" : "missing", size);
}

esp_err_t cardAudioStart(httpd_req_t *req, uint32_t id) {
  if (id == cardAudioId.load() && cardAudioState.load() != AudioIdle) return cardAudioStatus(req, id);
  if (scanIsRecording() || sdAudioBusy() || xSemaphoreTake(audioMutex, pdMS_TO_TICKS(60)) != pdTRUE)
    return cardAudioReply(req, id, "busy");
  const char *result = "busy";
  if (!microphone.recording.load() && xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    char pending[32], complete[32];
    audioPath(pending, id, "TMP");
    audioPath(complete, id, "WAV");
    const bool mounted = mountScanCard() && (SD.exists("/PLOTTER/VOICE") || SD.mkdir("/PLOTTER/VOICE"));
    const bool occupied = mounted && (SD.exists(pending) || SD.exists(complete));
    xSemaphoreGive(scanMediaMutex);
    if (!mounted) {
      result = "no_card";
    } else if (occupied) {
      result = "occupied";
    } else {
      cardAudioId.store(id);
      cardAudioBytes.store(0);
      cardAudioDiscard.store(false);
      cardAudioState.store(AudioCapturing);
      const bool started = microphone.start(finishCardAudio);
      if (!started) cardAudioState.store(AudioError);
      result = started ? "recording" : "error";
    }
  }
  xSemaphoreGive(audioMutex);
  return cardAudioReply(req, id, result);
}

esp_err_t cardAudioHandler(httpd_req_t *req) {
  char query[80], action[8];
  uint32_t id;
  if (!requestedScanId(req, id, query) || httpd_query_key_value(query, "op", action, sizeof(action)) != ESP_OK)
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid audio request");
  if (req->method == HTTP_GET && !strcmp(action, "state")) return cardAudioStatus(req, id);
  if (req->method == HTTP_GET && !strcmp(action, "file")) {
    uint32_t offset;
    if (!cardOffset(query, offset, audioFileLimit)) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid WAV offset");
    char path[32];
    audioPath(path, id, "WAV");
    return sendCardFile(req, path, offset, "audio/wav", audioFileLimit);
  }
  if (req->method == HTTP_POST) {
    if (!strcmp(action, "start")) return cardAudioStart(req, id);
    const bool cancel = !strcmp(action, "cancel");
    if (cancel || !strcmp(action, "stop")) {
      if (id == cardAudioId.load() && sdAudioBusy()) {
        if (cancel) cardAudioDiscard.store(true);
        microphone.stopping.store(true);
      }
      return cardAudioStatus(req, id);
    }
  }
  return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Unknown audio action");
}
