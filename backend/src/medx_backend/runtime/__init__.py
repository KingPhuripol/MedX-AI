"""The Case Graph runtime inside the backend (S1-R65 to R69 wiring).

- `jobs`: durable compile jobs, written with the data item that starts them, and the compile step;
- `runstore`: `PostgresRunStore`, the Output Store and run state behind `medx_graph.execute`;
- `gateway`: the Model Gateway adapters: `GatewayModelPort`, `PostgresCallSink`, `S3FileResolver`,
  the rules handlers registered on the Gateway, and the ProviderProfile;
- `runner`: `Runtime`, the in-process worker started in the app lifespan.

The graph logic itself (Compiler, Executor, handlers) is `medx_graph`; this package only stores,
schedules and connects it.
"""
