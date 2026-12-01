cmake_minimum_required(VERSION 3.16)

project(dusky_worker LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "" FORCE)
endif()

find_package(Threads REQUIRED)
find_path(TRANSCRIBE_INCLUDE_DIR transcribe.h REQUIRED)
find_library(TRANSCRIBE_LIBRARY transcribe REQUIRED)

add_executable(dusky_worker main.cpp)

target_include_directories(dusky_worker PRIVATE "${TRANSCRIBE_INCLUDE_DIR}")
target_link_libraries(dusky_worker PRIVATE "${TRANSCRIBE_LIBRARY}" Threads::Threads)
target_compile_options(dusky_worker PRIVATE -Wall -Wextra -Wpedantic)

set_target_properties(dusky_worker PROPERTIES
    BUILD_WITH_INSTALL_RPATH ON
    INSTALL_RPATH "$ORIGIN/native/lib;$ORIGIN"
    INSTALL_RPATH_USE_LINK_PATH OFF
)

install(TARGETS dusky_worker RUNTIME DESTINATION .)
