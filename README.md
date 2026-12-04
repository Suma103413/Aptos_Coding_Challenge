# Aptos P1: Omnichannel inventory reservation and allocation

Work in progress. See STATE.md for current status and DESIGN.md for architecture.

## Run
```bash
docker compose up --build
curl localhost:8001/health   # replica api1
curl localhost:8002/ready    # replica api2 (checks DB)
```
