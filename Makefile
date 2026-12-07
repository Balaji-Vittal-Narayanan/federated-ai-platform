.PHONY: setup test run eval demo doctor up down

setup:            ## create a virtualenv and install dependencies
	python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

test:             ## unit + end-to-end tests (offline, no API keys needed)
	.venv/bin/python -m pytest -q

run:              ## whole platform in one process on your Mac (reads .env)
	.venv/bin/python -m hub.services all

doctor:           ## which models the gateway can reach, and how to fix the rest
	@.venv/bin/python -m hub.doctor

eval:             ## release gate against the running platform
	.venv/bin/python -m hub.evaluation.harness

demo:             ## example requests against the running platform (run `make run` first)
	@echo "1. Registered agents"
	@.venv/bin/python -m hub.cli agents
	@echo ""
	@echo "2. alice (tech-ops engineer) asks the incident agent"
	@.venv/bin/python -m hub.cli ask --user alice --agent tech-ops-incident "Investigate INC0012345"
	@echo ""
	@echo "3. bob (clients staff) asks the policy agent"
	@.venv/bin/python -m hub.cli ask --user bob --agent clients-policy "How many days does a customer have to raise a card dispute?"
	@echo ""
	@echo "4. bob asks the incident agent: should be DENIED (he is not in tech-ops)"
	@.venv/bin/python -m hub.cli ask --user bob --agent tech-ops-incident "Investigate INC0012345" --expect-denied

up:               ## run every service in its own container
	cp -n .env.example .env || true
	docker compose up --build -d

down:
	docker compose down
