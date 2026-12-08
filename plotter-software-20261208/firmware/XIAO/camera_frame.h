#pragma once
#include <Arduino.h>
#include <esp_heap_caps.h>

struct Shot {
  uint8_t *data = nullptr;
  size_t capacity = 0;
  size_t length = 0;
  uint32_t number = 0;
  uint64_t capturedAtUs = 0;
  int width = 0, height = 0;
  int focus = -1;

  bool reserve(size_t bytes) {
    if (bytes <= capacity) return true;
    auto *next = static_cast<uint8_t *>(heap_caps_realloc(data, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (!next) return false;
    data = next;
    capacity = bytes;
    return true;
  }

  ~Shot() { if (data) free(data); }
};
