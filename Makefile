# System-wide install, used by packages: make install DESTDIR=... PREFIX=/usr
PREFIX ?= /usr/local
SHARE = $(DESTDIR)$(PREFIX)/share

all:

install:
	install -d $(SHARE)/meridian/meridian $(DESTDIR)$(PREFIX)/bin
	install -m644 meridian/*.py meridian/*.js meridian/*.css $(SHARE)/meridian/meridian
	printf '#!/bin/sh\nPYTHONPATH="%s$${PYTHONPATH:+:$$PYTHONPATH}" exec python3 -P -m meridian "$$@"\n' \
		"$(PREFIX)/share/meridian" > $(DESTDIR)$(PREFIX)/bin/meridian-browser
	chmod 755 $(DESTDIR)$(PREFIX)/bin/meridian-browser
	install -Dm644 data/app.meridian.Browser.desktop $(SHARE)/applications/app.meridian.Browser.desktop
	install -Dm644 data/app.meridian.Browser.svg $(SHARE)/icons/hicolor/scalable/apps/app.meridian.Browser.svg

.PHONY: all install
