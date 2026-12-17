PYTHON ?= python3
ODIN ?= odin
EXTENSION_JS := extension/msi-fan-control@msi.local/extension.js

.PHONY: test check install uninstall daemon clean

test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m py_compile \
		app/msi_fan_control.py \
		daemon/msi_fan_controld.py \
		tray/msi_fan_tray.py \
		tests/test_app_logic.py \
		tests/test_daemon_logic.py \
		tests/test_tray_logic.py
	bash -n install.sh uninstall.sh contrib/openrc/msi-fan-controld
	sh -n contrib/runit/msi-fan-controld/run
	$(PYTHON) -m json.tool extension/msi-fan-control@msi.local/metadata.json >/dev/null
	@if command -v desktop-file-validate >/dev/null 2>&1; then \
		desktop-file-validate data/org.msifancontrol.App.desktop data/org.msifancontrol.Tray.desktop; \
	else \
		echo "desktop-file-validate not installed; skipping desktop entry validation"; \
	fi
	@if command -v node >/dev/null 2>&1; then \
		tmp=$$(mktemp --suffix=.mjs); \
		cp $(EXTENSION_JS) $$tmp; \
		node --check $$tmp; \
		rm -f $$tmp; \
	else \
		echo "node not installed; skipping extension syntax check"; \
	fi

install:
	./install.sh

uninstall:
	./uninstall.sh

daemon:
	mkdir -p build
	$(ODIN) build daemon/msi_fan_controld.odin -file -o:speed -out:build/msi-fan-controld

clean:
	rm -rf build
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
