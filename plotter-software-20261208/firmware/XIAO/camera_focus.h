#pragma once
#include "ov5640_af_firmware.h"

// Control sequence and payload from Espressif esp32-camera, sensors/ov5640_af.c.
// Use sensor registers because Arduino's prebuilt camera may disable its AF API.
class CameraFocus {
 public:
  bool ready = false;
  bool continuous = false;
  int lastStatus = -1;

  bool begin(sensor_t *sensor) {
    if (!sensor || sensor->id.PID != OV5640_PID) return false;
    if (!write(sensor, 0x3000, 0x20)) return false;
    for (size_t i = 0; i < sizeof(ov5640_af_firmware); ++i) {
      if (!write(sensor, 0x8000 + i, ov5640_af_firmware[i])) {
        write(sensor, 0x3000, 0);
        return false;
      }
      if (i % 128 == 0) delay(1);
    }
    for (int address = 0x3022; address <= 0x3028; ++address) {
      if (!write(sensor, address, 0)) return false;
    }
    if (!write(sensor, 0x3029, 0x7f) || !write(sensor, 0x3000, 0)) return false;
    const uint32_t started = millis();
    while (millis() - started < 3000) {
      if (sensor->get_reg(sensor, 0x3029, 0xff) == 0x70) {
        ready = true;
        return start(sensor, true);
      }
      delay(10);
    }
    return false;
  }

  bool start(sensor_t *sensor, bool useContinuous) {
    if (!ready || !sensor) return false;
    if (!write(sensor, 0x3022, 0x01) || !write(sensor, 0x3022, 0x08) || !waitAck(sensor)) return false;
    if (!write(sensor, 0x3023, 1) ||
        !write(sensor, 0x3022, useContinuous ? 0x04 : 0x03) || !waitAck(sensor)) return false;
    continuous = useContinuous;
    status(sensor);
    return true;
  }

  int status(sensor_t *sensor) {
    lastStatus = ready && sensor ? sensor->get_reg(sensor, 0x3029, 0xff) : -1;
    return lastStatus;
  }

  bool lock(sensor_t *sensor) {
    if (!ready) return false;
    if (!continuous && status(sensor) == 0x10) return true;
    if (!start(sensor, false)) return false;
    const uint32_t started = millis();
    while (millis() - started < 4000) {
      const int value = status(sensor);
      if (value == 0x10) return true;
      if (value < 0 || value == 0x70) return false;
      delay(20);
    }
    return false;
  }

 private:
  bool write(sensor_t *sensor, int reg, int value) {
    return sensor->set_reg(sensor, reg, 0xff, value) == 0;
  }
  bool waitAck(sensor_t *sensor) {
    const uint32_t started = millis();
    while (millis() - started < 2000) {
      const int ack = sensor->get_reg(sensor, 0x3023, 0xff);
      if (ack == 0) return true;
      if (ack < 0) return false;
      delay(5);
    }
    return false;
  }
};
