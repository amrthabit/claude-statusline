ifeq ($(shell uname -s),Darwin)
# macOS: no static libc to link against, and Apple's ld spells --gc-sections
# as -dead_strip. Battery and disk IO come from IOKit (LABEL: macos-port).
CC      = cc
CFLAGS  = -O2 -Wall -Wextra -std=c11 -ffunction-sections -fdata-sections
LDFLAGS += -Wl,-dead_strip
LDLIBS  = -lm -framework IOKit -framework CoreFoundation
else
# musl's process init is ~10us vs glibc's ~430us - a measurable win on a
# binary spawned every second. Byte-for-byte parity verified (make test).
# Falls back to gcc when musl-tools isn't installed.
CC      := $(shell command -v musl-gcc >/dev/null 2>&1 && echo musl-gcc || echo gcc)
CFLAGS  = -O2 -Wall -Wextra -std=c11 -ffunction-sections -fdata-sections
LDFLAGS += -Wl,--gc-sections
# Static: skips the dynamic linker at every render (~0.5ms).
# Safe here - no NSS/DNS/locale use. `make STATIC=` for a dynamic build.
STATIC  = -static
LDFLAGS += $(STATIC)
LDLIBS  = -lm
endif

statusline-bin: statusline.c
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ statusline.c $(LDLIBS)

test: statusline-bin
	bash test/parity.sh

preview:
	bash scripts/preview.sh

clean:
	rm -f statusline-bin

.PHONY: test preview clean
