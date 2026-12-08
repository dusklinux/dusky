# Dusky Audio Studio — Native DSP Engine Build
# Builds locally against installed PipeWire, RNNoise, ONNX Runtime, and FFTW3f packages

CC      ?= cc
STRIP   ?= strip --strip-all

CFLAGS  ?= -O3 -pipe -fno-plt -fno-strict-aliasing -flto=auto -Wall -Wextra
CFLAGS  += -std=gnu23 -I.
# Keep the default binary portable for ISO distribution. Local installations
# may opt in with HOST_CFLAGS="-march=native -mtune=native".
HOST_CFLAGS ?=

PKGS = libpipewire-0.3 rnnoise libonnxruntime fftw3f
DEPS_OK := $(shell pkg-config --exists $(PKGS) && echo 1)
ifeq ($(DEPS_OK),)
$(error Missing build dependencies ($(PKGS)). Install with: sudo pacman -S pipewire rnnoise onnxruntime-cpu fftw)
endif

PW_CFLAGS = $(shell pkg-config --cflags $(PKGS))
PW_LIBS   = $(shell pkg-config --libs $(PKGS))

DSP_SRC = main.c dusky_nc.c
DSP_HDR = protocol.h dusky_nc.h

USE_MOLD ?= $(shell command -v mold >/dev/null 2>&1 && echo 1 || echo 0)
ifeq ($(USE_MOLD),1)
MOLD_FLAG = -fuse-ld=mold
else
MOLD_FLAG =
endif

LDLIBS  += $(PW_LIBS) -lm -lpthread
LDFLAGS += -Wl,-O1 -Wl,--sort-common -Wl,--as-needed -Wl,-z,pack-relative-relocs $(MOLD_FLAG) -flto=auto

.DELETE_ON_ERROR:

all: dusky_audio_dsp

dusky_audio_dsp: $(DSP_SRC) $(DSP_HDR) Makefile
	$(CC) $(CFLAGS) $(PW_CFLAGS) $(HOST_CFLAGS) $(LDFLAGS) $(DSP_SRC) $(LDLIBS) -o $@
	$(STRIP) $@

clean:
	rm -f dusky_audio_dsp *.o

.PHONY: all clean
