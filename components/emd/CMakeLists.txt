cmake_minimum_required(VERSION 3.22)

project(emd
    VERSION 1.0.0
    DESCRIPTION "Edge Motion Detector"
    LANGUAGES C
)

# ---------------------------------------------------------------------------
# C standard
# ---------------------------------------------------------------------------
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)
# Strict C11 hides POSIX declarations (clock_gettime, nanosleep, gmtime_r,
# getaddrinfo, ...). Ask for POSIX.1-2008 explicitly rather than GNU C.
add_compile_definitions(_POSIX_C_SOURCE=200809L)

# ---------------------------------------------------------------------------
# Build types
# ---------------------------------------------------------------------------
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# ---------------------------------------------------------------------------
# Compiler warnings / hardening
# ---------------------------------------------------------------------------
add_compile_options(
    -Wall -Wextra -Wpedantic
    -Wconversion -Wshadow -Wformat=2
    -Werror
)

# Hardening flags (security)
if(CMAKE_BUILD_TYPE MATCHES "Release|RelWithDebInfo")
    add_compile_options(
        -D_FORTIFY_SOURCE=2
        -fstack-protector-strong
    )
    if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64|amd64")
        add_compile_options(-fstack-clash-protection -fcf-protection=full)
    elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64")
        add_compile_options(-mbranch-protection=standard)
    endif()
endif()

# Debug: no optimisation, full debug info
if(CMAKE_BUILD_TYPE STREQUAL "Debug")
    add_compile_options(-O0 -g3)
endif()

# LTO for Release
if(CMAKE_BUILD_TYPE STREQUAL "Release")
    include(CheckIPOSupported)
    check_ipo_supported(RESULT _ipo_ok OUTPUT _ipo_err)
    if(_ipo_ok)
        set(CMAKE_INTERPROCEDURAL_OPTIMIZATION TRUE)
    endif()
endif()

# ---------------------------------------------------------------------------
# Version info (exposed to code via compile definitions)
# ---------------------------------------------------------------------------
set(EMD_VERSION_STRING "${PROJECT_VERSION}")
# Allow override from environment (CI sets this from git describe)
if(DEFINED ENV{EMD_GIT_COMMIT})
    set(EMD_GIT_COMMIT "$ENV{EMD_GIT_COMMIT}")
else()
    set(EMD_GIT_COMMIT "unknown")
endif()

add_compile_definitions(
    EMD_VERSION="${EMD_VERSION_STRING}"
    EMD_GIT_COMMIT="${EMD_GIT_COMMIT}"
)

# ---------------------------------------------------------------------------
# Include paths
# ---------------------------------------------------------------------------
include_directories(
    ${CMAKE_SOURCE_DIR}/include
    ${CMAKE_SOURCE_DIR}/third_party/mqtt-c/include
    ${CMAKE_SOURCE_DIR}/third_party/tomlc99
)

# ---------------------------------------------------------------------------
# Third-party: tomlc99
# ---------------------------------------------------------------------------
add_library(tomlc99 STATIC
    third_party/tomlc99/toml.c
)
target_include_directories(tomlc99 PUBLIC third_party/tomlc99)
# Vendored code: relax warnings
target_compile_options(tomlc99 PRIVATE -w)

# ---------------------------------------------------------------------------
# Third-party: mqtt-c (vendored stub)
# ---------------------------------------------------------------------------
add_library(mqtt_c STATIC
    third_party/mqtt-c/mqtt.c
    third_party/mqtt-c/mqtt_pal.c
)
target_include_directories(mqtt_c PUBLIC third_party/mqtt-c/include)
target_compile_options(mqtt_c PRIVATE -w)

# ---------------------------------------------------------------------------
# Core library (all emd modules except main)
# ---------------------------------------------------------------------------
set(EMD_CORE_SOURCES
    src/emd_config.c
    src/emd_log.c
    src/emd_metrics.c
    src/emd_net.c
    src/emd_rtsp.c
    src/emd_rtp.c
    src/emd_h264_depay.c
    src/emd_h265_depay.c
    src/emd_h264_parse.c
    src/emd_h265_parse.c
    src/emd_inspector.c
    src/emd_ringbuf.c
    src/emd_event.c
    src/emd_mux_mpegts.c
    src/emd_mux_fmp4.c
    src/emd_recorder.c
    src/emd_mqtt.c
    src/emd_supervisor.c
)

add_library(emd_core STATIC ${EMD_CORE_SOURCES})
target_link_libraries(emd_core PUBLIC tomlc99 mqtt_c m pthread)
target_include_directories(emd_core PUBLIC
    ${CMAKE_SOURCE_DIR}/include
    ${CMAKE_SOURCE_DIR}/third_party/mqtt-c/include
    ${CMAKE_SOURCE_DIR}/third_party/tomlc99
)

# ---------------------------------------------------------------------------
# Phase 2: libemd (library for emd-agent)
# ---------------------------------------------------------------------------
# Hot-path components only (RTSP/RTP/depay/inspector/ringbuf/muxer)
# Excludes standalone-only modules: supervisor, mqtt, config parser
set(LIBEMD_SOURCES
    src/emd_log.c
    src/emd_metrics.c
    src/emd_net.c
    src/emd_rtsp.c
    src/emd_rtp.c
    src/emd_h264_depay.c
    src/emd_h265_depay.c
    src/emd_h264_parse.c
    src/emd_h265_parse.c
    src/emd_inspector.c
    src/emd_ringbuf.c
    src/emd_event.c
    src/emd_mux_mpegts.c
    src/emd_mux_fmp4.c
    src/emd_recorder.c
    src/emd_cam.c
)

# Static library (for Go agent static linking where possible)
add_library(emd_static STATIC ${LIBEMD_SOURCES})
target_link_libraries(emd_static PUBLIC m pthread)
target_include_directories(emd_static PUBLIC
    ${CMAKE_SOURCE_DIR}/include
)
set_target_properties(emd_static PROPERTIES
    OUTPUT_NAME emd
    POSITION_INDEPENDENT_CODE ON
)

# Shared library (for Go agent dynamic linking)
add_library(emd_shared SHARED ${LIBEMD_SOURCES})
target_link_libraries(emd_shared PUBLIC m pthread)
target_include_directories(emd_shared PUBLIC
    ${CMAKE_SOURCE_DIR}/include
)
set_target_properties(emd_shared PROPERTIES
    OUTPUT_NAME emd
    VERSION ${PROJECT_VERSION}
    SOVERSION 1
)

# ---------------------------------------------------------------------------
# Motion-vector probe (optional): libemd_mvprobe.so for cvkit-detect.
# Links libavcodec dynamically (LGPL); the static emd binary never links it.
# Skipped, with a message, when libavcodec is not found.
# ---------------------------------------------------------------------------
# The grid scoring needs no libav: a static library for tests and tools.
add_library(emd_mvgrid STATIC src/emd_mvgrid.c)
target_link_libraries(emd_mvgrid PUBLIC m)
target_include_directories(emd_mvgrid PUBLIC ${CMAKE_SOURCE_DIR}/include)
set_target_properties(emd_mvgrid PROPERTIES POSITION_INDEPENDENT_CODE ON)

option(EMD_BUILD_MVPROBE "Build libemd_mvprobe.so if libavcodec is available" ON)
# cvkit's patched LGPL build (components/detect/ffmpeg/build.sh) installs
# libavcodec_cvkit / libavutil_cvkit; it is preferred when pkg-config sees it
# (PKG_CONFIG_PATH=/opt/cvkit/ffmpeg/lib/pkgconfig), else the system libavcodec.
option(EMD_MVPROBE_SYSTEM_LIBAV "Link libemd_mvprobe.so to the system libavcodec even if the cvkit build is found" OFF)
set(EMD_HAVE_MVPROBE OFF)
if(EMD_BUILD_MVPROBE)
    find_package(PkgConfig QUIET)
    if(PkgConfig_FOUND AND NOT EMD_MVPROBE_SYSTEM_LIBAV)
        pkg_check_modules(LIBAV QUIET IMPORTED_TARGET libavcodec_cvkit libavutil_cvkit)
        if(LIBAV_FOUND)
            set(LIBAV_libavcodec_VERSION "${LIBAV_libavcodec_cvkit_VERSION} (cvkit build)")
        endif()
    endif()
    if(PkgConfig_FOUND AND NOT LIBAV_FOUND)
        pkg_check_modules(LIBAV QUIET IMPORTED_TARGET libavcodec libavutil)
    endif()
    if(LIBAV_FOUND)
        add_library(emd_mvprobe SHARED src/emd_mvgrid.c src/emd_mvprobe.c)
        target_link_libraries(emd_mvprobe PRIVATE PkgConfig::LIBAV m pthread)
        target_include_directories(emd_mvprobe PUBLIC ${CMAKE_SOURCE_DIR}/include)
        # libav headers are not ours to warn about
        target_include_directories(emd_mvprobe SYSTEM PRIVATE ${LIBAV_INCLUDE_DIRS})
        # a libavcodec outside the default search path (a patched build) is
        # found at build time; installs rely on ld.so.conf or LD_LIBRARY_PATH
        set_target_properties(emd_mvprobe PROPERTIES OUTPUT_NAME emd_mvprobe
            BUILD_RPATH "${LIBAV_LIBRARY_DIRS}")
        set(EMD_HAVE_MVPROBE ON)
        message(STATUS "libemd_mvprobe: libavcodec ${LIBAV_libavcodec_VERSION}")
    else()
        message(STATUS "libemd_mvprobe: libavcodec not found (pkg-config), skipped")
    endif()
endif()

# ---------------------------------------------------------------------------
# Main executable
# ---------------------------------------------------------------------------
add_executable(emd src/main.c)
target_link_libraries(emd PRIVATE emd_core)

# Static PIE
if(CMAKE_C_COMPILER_ID MATCHES "GNU|Clang")
    target_link_options(emd PRIVATE -static-pie)
endif()

# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
option(BUILD_TESTS "Build unit tests" ON)
if(BUILD_TESTS)
    enable_testing()
    add_subdirectory(tests)
endif()

# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------
# Standalone binary
install(TARGETS emd DESTINATION bin)

# Phase 2: libemd libraries and headers
install(TARGETS emd_static emd_shared
    ARCHIVE DESTINATION lib
    LIBRARY DESTINATION lib
    RUNTIME DESTINATION bin
)

# Phase 2: Install agent ABI header + required Phase 1 headers
install(FILES
    ${CMAKE_SOURCE_DIR}/include/emd/agent_abi.h
    ${CMAKE_SOURCE_DIR}/include/emd/config.h
    ${CMAKE_SOURCE_DIR}/include/emd/event.h
    ${CMAKE_SOURCE_DIR}/include/emd/recorder.h
    ${CMAKE_SOURCE_DIR}/include/emd/inspector.h
    ${CMAKE_SOURCE_DIR}/include/emd/ringbuf.h
    ${CMAKE_SOURCE_DIR}/include/emd/log.h
    DESTINATION include/emd
)

# Optional: install all headers (for debugging / development)
install(FILES
    ${CMAKE_SOURCE_DIR}/include/emd/metrics.h
    ${CMAKE_SOURCE_DIR}/include/emd/net.h
    ${CMAKE_SOURCE_DIR}/include/emd/rtsp.h
    ${CMAKE_SOURCE_DIR}/include/emd/rtp.h
    ${CMAKE_SOURCE_DIR}/include/emd/h264_depay.h
    ${CMAKE_SOURCE_DIR}/include/emd/h265_depay.h
    ${CMAKE_SOURCE_DIR}/include/emd/h264_parse.h
    ${CMAKE_SOURCE_DIR}/include/emd/h265_parse.h
    ${CMAKE_SOURCE_DIR}/include/emd/mqtt.h
    ${CMAKE_SOURCE_DIR}/include/emd/supervisor.h
    DESTINATION include/emd
)
