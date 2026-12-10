.PHONY: test demo relabel-demo relabel-report bench run
test:
	python3 -m unittest
demo:
	python3 -m service demo
relabel-demo:
	rm -f state/relabel-demo.sqlite3 state/relabel-demo.sqlite3-wal state/relabel-demo.sqlite3-shm
	python3 -m service --db state/relabel-demo.sqlite3 demo --scenario fixtures/relabel-demo.json
relabel-report:
	python3 scripts/relabel_report.py
bench:
	python3 scripts/check_concurrency.py
run:
	python3 -m service serve
