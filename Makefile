.PHONY: test demo demo-server clean

PYTHON ?= python3

test:
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) scripts/demo.py

# Start a standalone deployment target for manual poking.
demo-server:
	$(PYTHON) -m deployc.server --port 8420 --state .deployc-target.json

clean:
	rm -rf .deployc .deployc-target.json
