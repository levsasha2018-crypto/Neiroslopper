#pragma once
#include <ESP_I2S.h>
#include <atomic>
#include <math.h>

// Seeed Sense microphone: PDM clock GPIO42, data GPIO41.
// Record only after an explicit request. DMA is stopped outside a recording.
class CameraAudio {
 public:
  using Completion = void (*)(CameraAudio &);
  static constexpr uint32_t rate = 16000;
  static constexpr size_t capacity = rate * 2 * 30;
  std::atomic<bool> recording{false};
  std::atomic<bool> stopping{false};
  std::atomic<size_t> used{0};
  std::atomic<int> level{0};
  uint8_t *buffer = nullptr;
  uint32_t id = 0;
  bool failed = false;

  bool start(Completion completion = nullptr) {
    if (recording.load()) return false;
    release();
    buffer = static_cast<uint8_t *>(heap_caps_malloc(capacity + 44, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (!buffer) return false;
    microphone.setPinsPdmRx(42, 41);
    microphone.setTimeout(150);
    if (!microphone.begin(I2S_MODE_PDM_RX, rate, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO)) {
      release();
      failed = true;
      return false;
    }
    failed = false;
    onComplete = completion;
    used.store(0);
    level.store(0);
    stopping.store(false);
    recording.store(true);
    ++id;
    if (xTaskCreatePinnedToCore(task, "microphone", 4096, this, 2, nullptr, 0) != pdPASS) {
      recording.store(false);
      microphone.end();
      release();
      return false;
    }
    return true;
  }

  bool stop() {
    stopping.store(true);
    const uint32_t began = millis();
    while (recording.load() && millis() - began < 1500) delay(5);
    return !recording.load() && !failed && used.load() >= rate/2;
  }

  void release() {
    if (recording.load()) return;
    if (buffer) free(buffer);
    buffer = nullptr;
    used.store(0);
  }

  size_t wav() {
    if (!buffer || recording.load()) return 0;
    const uint32_t bytes = used.load();
    memcpy(buffer, "RIFF", 4);
    number(4, bytes + 36);
    memcpy(buffer + 8, "WAVEfmt ", 8);
    number(16, 16);
    buffer[20] = 1; buffer[21] = 0;
    buffer[22] = 1; buffer[23] = 0;
    number(24, rate);
    number(28, rate * 2);
    buffer[32] = 2; buffer[33] = 0;
    buffer[34] = 16; buffer[35] = 0;
    memcpy(buffer + 36, "data", 4);
    number(40, bytes);
    return bytes + 44;
  }

 private:
  I2SClass microphone{I2S_NUM_0};
  Completion onComplete = nullptr;

  void number(size_t offset, uint32_t value) {
    for (int i = 0; i < 4; ++i) buffer[offset+i] = (value >> (8*i)) & 0xff;
  }

  static void task(void *context) {
    auto self = static_cast<CameraAudio *>(context);
    int16_t samples[320];
    while (!self->stopping.load() && self->used.load() < capacity) {
      size_t count = self->microphone.readBytes(reinterpret_cast<char *>(samples), sizeof(samples));
      if (count == 0 || count % 2) { self->failed = true; break; }
      size_t current = self->used.load();
      count = min(count, capacity - current);
      double energy = 0;
      for (size_t i = 0; i < count/2; ++i) energy += static_cast<double>(samples[i]) * samples[i];
      self->level.store(static_cast<int>(sqrt(energy / (count/2)) / 32768 * 10000));
      memcpy(self->buffer + 44 + current, samples, count);
      self->used.store(current + count);
    }
    const auto completion = self->onComplete;
    self->microphone.end();
    self->recording.store(false);
    if (completion) completion(*self);
    vTaskDelete(nullptr);
  }
};
