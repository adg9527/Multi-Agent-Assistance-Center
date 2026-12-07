demo:
	docker compose up --build

test:
	python -m unittest discover -v

bench:
	python -m bench.routing
