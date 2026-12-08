#pragma once

#include <SD.h>
#include <SPI.h>
#include <esp_rom_crc.h>

// Whole-pass archive: magic, timestamped JPEG records, then a zero-length end record.
constexpr char scanMagic[] = "JDSCAN1\n";
constexpr uint32_t scanMaxBytes = 1024UL * 1024 * 1024;
constexpr uint32_t scanMaxMs = 20UL * 60 * 1000;
constexpr uint16_t scanTransferPort = 83;
constexpr size_t scanFrameMaxBytes = 8000000;
struct __attribute__((packed)) ScanRecordHeader {
  uint64_t capturedUs;
  uint32_t number;
  uint32_t length;
  uint32_t crc;
};
static_assert(sizeof(ScanRecordHeader) == 20);
constexpr size_t scanIndexCapacity = 1024UL * 1024 / sizeof(ScanRecordHeader);
constexpr size_t scanIndexLimit = sizeof(scanMagic) - 1 + scanIndexCapacity * sizeof(ScanRecordHeader);

enum ScanState { ScanIdle, ScanRecording, ScanComplete, ScanError };
SemaphoreHandle_t scanMediaMutex = nullptr;
std::atomic<ScanState> scanState{ScanIdle};
std::atomic<bool> scanCardMounted{false}, scanStop{false};
std::atomic<bool> scanTransferReady{false};
std::atomic<bool> scanIndexReady{false};
std::atomic<uint32_t> scanCount{0}, scanBytes{0}, scanFirstMs{0}, scanLastMs{0};
std::atomic<const char *> scanFailure{""};
uint32_t scanId = 0;

bool scanIsRecording() { return scanState.load() == ScanRecording; }

bool mountScanCard() {
  if (scanCardMounted.load()) return true;
  if (!SD.begin(21, SPI, 20000000) || SD.cardType() == CARD_NONE ||
      (!SD.exists("/PLOTTER") && !SD.mkdir("/PLOTTER"))) {
    SD.end();
    return false;
  }
  scanCardMounted.store(true);
  return true;
}

void scanPath(char *path, uint32_t id, const char *suffix) {
  snprintf(path, 24, "/PLOTTER/%08lx.%s", static_cast<unsigned long>(id), suffix);
}

bool saveScanIndex(uint32_t id, const ScanRecordHeader *records, size_t count) {
  char pending[24], complete[24];
  scanPath(pending, id, "IXT");
  scanPath(complete, id, "IDX");
  File index = SD.open(pending, FILE_WRITE);
  constexpr size_t magicBytes = sizeof(scanMagic) - 1;
  const size_t bytes = count * sizeof(*records);
  const bool written = index && index.write(reinterpret_cast<const uint8_t *>(scanMagic), magicBytes) == magicBytes &&
                       index.write(reinterpret_cast<const uint8_t *>(records), bytes) == bytes;
  index.close();
  if (written && SD.rename(pending, complete)) return true;
  SD.remove(pending);
  return false;
}

void recordScanTask(void *) {
  xSemaphoreTake(scanMediaMutex, portMAX_DELAY);
  char pending[24], complete[24];
  scanPath(pending, scanId, "TMP");
  scanPath(complete, scanId, "JDS");
  File file = SD.open(pending, FILE_WRITE);
  const uint32_t started = millis();
  const char *error = "";
  uint32_t bytes = sizeof(scanMagic) - 1, count = 0;
  uint64_t lastCapture = 0;
  // Keep the index in PSRAM while capture is running. Write it once after the JPEG archive closes.
  auto *records = static_cast<ScanRecordHeader *>(heap_caps_malloc(scanIndexCapacity * sizeof(ScanRecordHeader),
                                                                   MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  if (!file || file.write(reinterpret_cast<const uint8_t *>(scanMagic), bytes) != bytes) {
    error = "SD write failed";
  }
  {
    Shot shot;
    unsigned missed = 0;
    while (!*error && !scanStop.load()) {
      if (millis() - started >= scanMaxMs) { error = "Recording timed out"; break; }
      if (!getShot(shot, false, 0, previewSize.load()) || shot.capturedAtUs <= lastCapture) {
        if (++missed >= 3) error = "No fresh camera frames";
        vTaskDelay(1);
        continue;
      }
      missed = 0;
      if (bytes + sizeof(ScanRecordHeader) * 2 + shot.length > scanMaxBytes) {
        error = "Recording reached its file size limit";
        break;
      }
      ScanRecordHeader header{shot.capturedAtUs, count + 1, static_cast<uint32_t>(shot.length),
                              esp_rom_crc32_le(0, shot.data, shot.length)};
      if (file.write(reinterpret_cast<const uint8_t *>(&header), sizeof(header)) != sizeof(header) ||
          file.write(shot.data, shot.length) != shot.length) {
        error = "SD write failed";
        break;
      }
      if (records && count < scanIndexCapacity) records[count] = header;
      bytes += sizeof(header) + shot.length;
      lastCapture = shot.capturedAtUs;
      scanLastMs.store(lastCapture / 1000);
      if (++count == 1) scanFirstMs.store(lastCapture / 1000);
      scanCount.store(count);
      scanBytes.store(bytes);
      vTaskDelay(1);
    }
  }
  if (!*error && !count) error = "No frames recorded";
  if (!*error) {
    ScanRecordHeader end{static_cast<uint64_t>(esp_timer_get_time()), count + 1, 0, 0};
    if (file.write(reinterpret_cast<const uint8_t *>(&end), sizeof(end)) != sizeof(end)) {
      error = "SD write failed";
    } else {
      bytes += sizeof(end);
      if (records && count < scanIndexCapacity) records[count] = end;
      file.flush();
    }
  }
  file.close();
  if (!*error && !SD.rename(pending, complete)) error = "Could not finalize the scan file";
  scanIndexReady.store(!*error && records && count < scanIndexCapacity && saveScanIndex(scanId, records, count + 1));
  free(records);
  scanFailure.store(error);
  scanBytes.store(bytes);
  xSemaphoreGive(scanMediaMutex);
  scanState.store(*error ? ScanError : ScanComplete);
  vTaskDelete(nullptr);
}

bool requestedScanId(httpd_req_t *req, uint32_t &id, char *query) {
  char raw[9];
  if (httpd_req_get_url_query_str(req, query, 80) != ESP_OK ||
      httpd_query_key_value(query, "id", raw, sizeof(raw)) != ESP_OK || strlen(raw) != 8 ||
      strspn(raw, "0123456789abcdef") != 8) return false;
  id = strtoul(raw, nullptr, 16);
  return id != 0;
}

esp_err_t scanReply(httpd_req_t *req, uint32_t id, const char *state, const char *error = "", uint32_t bytes = 0,
                   bool indexed = false) {
  const bool current = id == scanId && id != 0;
  const uint32_t count = current ? scanCount.load() : 0;
  const uint32_t elapsed = current && count > 1 ? scanLastMs.load() - scanFirstMs.load() : 0;
  char json[340];
  snprintf(json, sizeof(json), "{\"id\":\"%08lx\",\"state\":\"%s\",\"error\":\"%s\","
    "\"bytes\":%lu,\"frames\":%lu,\"elapsed_ms\":%lu,\"clock_us\":%llu,\"sd_ready\":%s,"
    "\"transfer_port\":%u,\"index_ready\":%s}",
    static_cast<unsigned long>(id), state, error, static_cast<unsigned long>(bytes),
    static_cast<unsigned long>(count), static_cast<unsigned long>(elapsed),
    static_cast<unsigned long long>(esp_timer_get_time()), scanCardMounted.load() ? "true" : "false",
    scanTransferReady.load() ? static_cast<unsigned>(scanTransferPort) : 0U, indexed ? "true" : "false");
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_sendstr(req, json);
}

esp_err_t scanStatusHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id;
  if (!requestedScanId(req, id, query)) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid scan ID");
  if (id == scanId) {
    switch (scanState.load()) {
      case ScanRecording: return scanReply(req, id, scanStop.load() ? "closing" : "recording", "", scanBytes.load());
      case ScanComplete: return scanReply(req, id, "ready", "", scanBytes.load(), scanIndexReady.load());
      case ScanError: return scanReply(req, id, "error", scanFailure.load());
      default: break;
    }
  }
  if (xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(40)) != pdTRUE) return scanReply(req, id, "busy");
  char path[24];
  scanPath(path, id, "JDS");
  File file = scanCardMounted.load() ? SD.open(path, FILE_READ) : File();
  const uint32_t bytes = file ? file.size() : 0;
  file.close();
  scanPath(path, id, "IDX");
  const bool indexed = bytes && SD.exists(path);
  xSemaphoreGive(scanMediaMutex);
  return scanReply(req, id, bytes ? "ready" : "missing", "", bytes, indexed);
}

esp_err_t scanStartHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id;
  if (!requestedScanId(req, id, query)) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid scan ID");
  if (id == scanId && scanState.load() != ScanIdle) return scanStatusHandler(req);
  if (!cameraReady) return scanReply(req, id, "error", "Camera unavailable");
  if (scanIsRecording() || sdAudioBusy() || xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(40)) != pdTRUE)
    return scanReply(req, id, "busy");
  const char *error = "";
  if (!mountScanCard()) {
    error = "No writable microSD";
  } else {
    char pending[24], complete[24];
    scanPath(pending, id, "TMP");
    scanPath(complete, id, "JDS");
    if (SD.exists(pending) || SD.exists(complete)) error = "Scan ID already exists";
  }
  if (!*error) {
    scanId = id;
    scanCount.store(0);
    scanBytes.store(0);
    scanFirstMs.store(0);
    scanLastMs.store(0);
    scanStop.store(false);
    scanIndexReady.store(false);
    scanState.store(ScanRecording);
    if (xTaskCreate(recordScanTask, "scan-sd", 6144, nullptr, 3, nullptr) != pdPASS) {
      error = "Could not start SD recorder";
      scanFailure.store(error);
      scanState.store(ScanError);
    }
  }
  xSemaphoreGive(scanMediaMutex);
  return scanReply(req, id, *error ? "error" : "recording", error);
}

esp_err_t scanStopHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id;
  if (!requestedScanId(req, id, query)) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid scan ID");
  if (id == scanId && scanIsRecording()) scanStop.store(true);
  return scanStatusHandler(req);
}

bool cardOffset(const char *query, uint32_t &offset, uint32_t limit) {
  char raw[12], *end;
  if (httpd_query_key_value(query, "offset", raw, sizeof(raw)) != ESP_OK) return false;
  const unsigned long value = strtoul(raw, &end, 10);
  if (!raw[0] || *end || strspn(raw, "0123456789") != strlen(raw) || value > limit) return false;
  offset = value;
  return true;
}

esp_err_t sendCardFile(httpd_req_t *req, const char *path, uint32_t offset, const char *mediaType, uint32_t limit) {
  if (scanIsRecording() || sdAudioBusy() || xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(40)) != pdTRUE) {
    httpd_resp_set_status(req, "409 Conflict");
    return httpd_resp_sendstr(req, "microSD busy");
  }
  File file = scanCardMounted.load() ? SD.open(path, FILE_READ) : File();
  esp_err_t result;
  const uint32_t bytes = file ? file.size() : 0;
  if (!bytes || bytes > limit || offset > bytes || !file.seek(offset)) {
    result = httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "Completed file unavailable");
  } else {
    constexpr size_t block = 16384;
    auto *buffer = static_cast<uint8_t *>(malloc(block));
    if (!buffer) {
      result = httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Not enough download memory");
    } else {
      char length[16], start[16];
      snprintf(length, sizeof(length), "%lu", static_cast<unsigned long>(bytes));
      snprintf(start, sizeof(start), "%lu", static_cast<unsigned long>(offset));
      httpd_resp_set_type(req, mediaType);
      httpd_resp_set_hdr(req, "X-Scan-Length", length);
      httpd_resp_set_hdr(req, "X-Scan-Offset", start);
      result = ESP_OK;
      while (result == ESP_OK && file.position() < bytes) {
        const auto size = file.read(buffer, block);
        result = size && size <= block ? httpd_resp_send_chunk(req, reinterpret_cast<const char *>(buffer), size) : ESP_FAIL;
        vTaskDelay(1);
      }
      if (result == ESP_OK) result = httpd_resp_send_chunk(req, nullptr, 0);
      free(buffer);
    }
  }
  file.close();
  xSemaphoreGive(scanMediaMutex);
  return result;
}

esp_err_t scanDownloadHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id, offset;
  if (!requestedScanId(req, id, query) || !cardOffset(query, offset, scanMaxBytes))
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid scan or download offset");
  char path[24];
  scanPath(path, id, "JDS");
  return sendCardFile(req, path, offset, "application/octet-stream", scanMaxBytes);
}

class ScanArchiveReader {
 public:
  File file;
  uint32_t bytes = 0;

  bool open(httpd_req_t *req, uint32_t id) {
    locked = !scanIsRecording() && !sdAudioBusy() && xSemaphoreTake(scanMediaMutex, pdMS_TO_TICKS(40)) == pdTRUE;
    if (!locked) {
      httpd_resp_set_status(req, "409 Conflict");
      httpd_resp_sendstr(req, "microSD busy");
      return false;
    }
    char path[24];
    scanPath(path, id, "JDS");
    if (scanCardMounted.load()) file = SD.open(path, FILE_READ);
    bytes = file ? file.size() : 0;
    char magic[sizeof(scanMagic) - 1];
    if (bytes <= sizeof(magic) + sizeof(ScanRecordHeader) || bytes > scanMaxBytes ||
        file.read(reinterpret_cast<uint8_t *>(magic), sizeof(magic)) != sizeof(magic) ||
        memcmp(magic, scanMagic, sizeof(magic))) {
      httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "Completed scan unavailable");
      return false;
    }
    return true;
  }

  ~ScanArchiveReader() {
    file.close();
    if (locked) xSemaphoreGive(scanMediaMutex);
  }

 private:
  bool locked = false;
};

esp_err_t scanIndexHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id;
  if (!requestedScanId(req, id, query)) return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid scan ID");
  char path[24];
  scanPath(path, id, "IDX");
  return sendCardFile(req, path, 0, "application/octet-stream", scanIndexLimit);
}

struct ScanFrameRange { uint32_t offset, length; };
static_assert(sizeof(ScanFrameRange) == 8);

esp_err_t scanFramesHandler(httpd_req_t *req) {
  char query[80];
  uint32_t id;
  ScanFrameRange ranges[32];
  const size_t body = req->content_len;
  if (!requestedScanId(req, id, query) || !body || body > sizeof(ranges) || body % sizeof(ranges[0]))
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid frame selection");
  auto *input = reinterpret_cast<char *>(ranges);
  for (size_t consumed = 0; consumed < body;) {
    const int received = httpd_req_recv(req, input + consumed, body - consumed);
    if (received <= 0) return ESP_FAIL;
    consumed += received;
  }

  ScanArchiveReader archive;
  if (!archive.open(req, id)) return ESP_OK;
  const size_t count = body / sizeof(ranges[0]);
  uint32_t end = sizeof(scanMagic) - 1 + sizeof(ScanRecordHeader), total = 0;
  for (size_t i = 0; i < count; ++i) {
    const auto &range = ranges[i];
    if (range.offset < end || range.offset > archive.bytes || !range.length || range.length > scanFrameMaxBytes ||
        range.length > archive.bytes - range.offset)
      return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Frame selection outside scan");
    end = range.offset + range.length;
    total += range.length;
  }

  constexpr size_t block = 16384;
  auto *buffer = static_cast<uint8_t *>(malloc(block));
  if (!buffer) return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Not enough download memory");
  char length[16];
  snprintf(length, sizeof(length), "%lu", static_cast<unsigned long>(total));
  httpd_resp_set_type(req, "application/octet-stream");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "X-Selected-Length", length);
  esp_err_t result = ESP_OK;
  for (size_t i = 0; i < count && result == ESP_OK; ++i) {
    const auto &range = ranges[i];
    if (!archive.file.seek(range.offset)) { result = ESP_FAIL; break; }
    for (size_t remaining = range.length; remaining && result == ESP_OK;) {
      const size_t chunk = remaining < block ? remaining : block;
      if (archive.file.read(buffer, chunk) != chunk) { result = ESP_FAIL; break; }
      result = httpd_resp_send_chunk(req, reinterpret_cast<const char *>(buffer), chunk);
      remaining -= chunk;
    }
    vTaskDelay(1);
  }
  free(buffer);
  return result == ESP_OK ? httpd_resp_send_chunk(req, nullptr, 0) : result;
}
