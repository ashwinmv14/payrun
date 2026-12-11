# Credits

PayRun starts from **brief-graph-diagrid** by Nasiko:
https://github.com/nasiko-ankit/brief-graph-diagrid (copied at commit 5cbd9d3, version 1.1.6,
without its git history). Its durable runner (src/durable.py), Nasiko state store client
(src/nasiko_state.py, src/store.py), Relate graph helpers (src/graphdb.py), telemetry
(src/telemetry.py, src/nasiko_trace.py), A2A executor/request handler, crash switch and tests
come from that repo. What we built on Dec 11 is listed in the README.

Licences: the source repo ships no LICENSE file (no licence is stated in it). Its README lists the
licences of its notable dependencies: `diagrid` is BUSL-1.1; `relate-db` is Apache-2.0.
