# Test fixtures

`services.json` is a made-up catalogue for the test suite: twelve fictional
services (ids 9001–9012, owner "Example Lab") covering every node and the
capability combinations the retrieval tests need. It is not EnerTEF
catalogue content and must never be ingested into a real deployment.

The real catalogue, `data/services.json`, is generated from enertef.eu with
`app.catalogue_fetch` and `app.catalogue_sync` and is not kept in git (see
docs/ingestion.md).
