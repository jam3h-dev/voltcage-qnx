# VoltCage QNX - cross-compile the 4 QNX 8.0 x86_64 target binaries with qcc.
# Requires the QNX SDP 8.0 environment (qnxsdp-env.bat / qnxsdp-env.sh) to be sourced.
#
#   make            # build all 4 binaries into build/
#   make clean
#   make ARCH=aarch64le  # optional: Raspberry Pi 4 / aarch64 target

ARCH     ?= x86_64
QCC      ?= qcc
VARIANT  := gcc_nto$(ARCH)
CFLAGS   ?= -O2
CFLAGS   += -V$(VARIANT) -std=gnu11 -Wall -Wextra -Wno-unused-parameter -Iinclude -D_QNX_SOURCE
BUILD    ?= $(if $(filter x86_64,$(ARCH)),build,build-$(ARCH))

BINS := evse_safety_rm evse_ai_advisor evse_supervisor evse_fault_cli
HDRS := include/evse_protocol.h include/sha256.h

LIBS_evse_safety_rm  := -lslog2 -lm
LIBS_evse_ai_advisor := -lslog2 -lm
LIBS_evse_supervisor := -lslog2 -lsocket -lm
LIBS_evse_fault_cli  := -lm

all: $(addprefix $(BUILD)/,$(BINS))

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/%: src/%.c $(HDRS) | $(BUILD)
	$(QCC) $(CFLAGS) -o $@ $< $(LIBS_$*)

clean:
	rm -rf $(BUILD)

.PHONY: all clean
