cmake_minimum_required(VERSION 3.20.0)

set(BOARD_ROOT ${CMAKE_CURRENT_SOURCE_DIR})
set(DTS_ROOT ${CMAKE_CURRENT_SOURCE_DIR})

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(watch_clock_bringup C CXX)

target_include_directories(app PRIVATE include)
target_sources(app PRIVATE
  src/main.c
  src/diagnostics/ble_diag.c
  src/diagnostics/gps_nmea.c
  src/drivers/bmi260.c
  src/drivers/bmi260_fifo.c
  src/drivers/buzzer_drv.c
  src/drivers/oled_display.c
  src/services/ble_protocol.c
)

target_sources_ifdef(CONFIG_WATCH_CLOCK_BLE_STREAM app PRIVATE
  src/services/ble_stream.c
)

target_sources_ifdef(CONFIG_WATCH_CLOCK_MODE_INFERENCE app PRIVATE
  src/ml/tinyml_runner.cc
)
