#pragma once

// Explicit opt-in for the selected Seeed XIAO ESP32-S3 SENSE expansion board
// with its compatible OV5640 flex. NOT generic ESP32-CAM or bare XIAO.
// Source: https://wiki.seeedstudio.com/xiao_esp32s3_camera_usage/
#if defined(PLOTTER_CAMERA_XIAO_SENSE_OV5640)
  #if !defined(ARDUINO_XIAO_ESP32S3)
    #error "Select the XIAO_ESP32S3 board for the Sense camera profile."
  #endif
constexpr bool PINMAP_VERIFIED = true; // Documentation checked, not a physical test.
constexpr int CAM_D0 = 15, CAM_D1 = 17, CAM_D2 = 18, CAM_D3 = 16;
constexpr int CAM_D4 = 14, CAM_D5 = 12, CAM_D6 = 11, CAM_D7 = 48;
constexpr int CAM_XCLK = 10, CAM_PCLK = 13, CAM_VSYNC = 38, CAM_HREF = 47;
constexpr int CAM_SDA = 40, CAM_SCL = 39;
constexpr int CAM_RESET = -1, CAM_PWDN = -1;
#else
// Safe generic default: no guessed GPIOs, no camera initialisation.
constexpr bool PINMAP_VERIFIED = false;
constexpr int CAM_D0 = -1, CAM_D1 = -1, CAM_D2 = -1, CAM_D3 = -1;
constexpr int CAM_D4 = -1, CAM_D5 = -1, CAM_D6 = -1, CAM_D7 = -1;
constexpr int CAM_XCLK = -1, CAM_PCLK = -1, CAM_VSYNC = -1, CAM_HREF = -1;
constexpr int CAM_SDA = -1, CAM_SCL = -1;
constexpr int CAM_RESET = -1, CAM_PWDN = -1;
#endif
