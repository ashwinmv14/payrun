"""Draw the Relate seed graph as docs/graph.html (for the demo video).

    .venv/bin/python scripts/graph_view.py

Opens src/data/payrun.rl READ-ONLY, pulls every node and relationship, and runs the agent's own
check queries (imported from src/graphdb.py, not rewritten) to find the held invoices and the
path that explains each hold. Writes one self-contained HTML file; the only network fetch is
vis-network from cdn.jsdelivr.net.
"""

from __future__ import annotations

import html
import os
import json
import sys
from pathlib import Path

import relate

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import graphdb  # noqa: E402  (the agent's query constants and graph file path)

OUT = ROOT / "docs" / "graph.html"
TITLE = "PayRun: what the Relate checks catch"

# The checks the agent runs, in graphdb.checks() order: (heading, query constant name).
CHECKS = [
    ("(a) Duplicate: same vendor + amount as a paid invoice", "DUPLICATE"),
    ("(a) Already paid", "ALREADY_PAID"),
    ("(b) Vendor shares a bank account", "SHARED_ACCOUNT"),
    ("(c) Already in another open batch", "OTHER_BATCH"),
]

STYLE = {  # label -> vis-network node style
    "Vendor": {"shape": "box", "color": {"background": "#dbeafe", "border": "#1d4ed8"}},
    "BankAccount": {"shape": "diamond", "size": 38, "color": {"background": "#fde68a", "border": "#b45309"}},
    "Payment": {"shape": "triangle", "size": 34, "color": {"background": "#e9d5ff", "border": "#7e22ce"}},
    "Batch": {"shape": "hexagon", "size": 38, "color": {"background": "#fed7aa", "border": "#c2410c"}},
    "PaidInvoice": {"shape": "ellipse", "color": {"background": "#e5e7eb", "border": "#4b5563"}},
    "OkInvoice": {"shape": "ellipse", "color": {"background": "#bbf7d0", "border": "#15803d"}},
    "HeldInvoice": {"shape": "ellipse", "color": {"background": "#fecaca", "border": "#dc2626"},
                    "borderWidth": 4, "font": {"color": "#991b1b", "bold": True}},
}
RED = "#dc2626"
SEED = int(os.environ.get("GRAPH_SEED", "1"))  # vis-network layout seed: same picture on every load


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def read_graph(path: Path):
    db = relate.connect(str(path), read_only=True)
    try:
        nodes = db.execute("MATCH (n) RETURN labels(n) AS labels, properties(n) AS p").fetchall()
        edges = db.execute("MATCH (a)-[r]->(b) RETURN a.id AS src, type(r) AS type, b.id AS dst").fetchall()
        results = {name: db.execute(getattr(graphdb, name)).fetchall() for _, name in CHECKS}
    finally:
        db.close()
    return [dict(n) for n in nodes], [dict(e) for e in edges], {k: [dict(r) for r in v] for k, v in results.items()}


def reason_paths(nodes, edges, results):
    """{invoice id: set of (src, type, dst) edges on the path that explains its hold}."""
    by_id = {n["p"]["id"]: n for n in nodes}
    name_to_id = {n["p"]["name"]: n["p"]["id"] for n in nodes if "Vendor" in n["labels"]}
    out = {e["src"]: e["dst"] for e in edges if e["type"] in ("BILLED_BY", "PAYS_TO")}  # each has one
    settles = {e["src"]: e["dst"] for e in edges if e["type"] == "SETTLES"}
    paths: dict[str, set] = {}

    def add(inv, *es):
        paths.setdefault(inv, set()).update(es)

    for r in results["DUPLICATE"]:
        inv, vendor = r["invoice"], out[r["invoice"]]
        paid = settles[r["payment"]]
        assert by_id[paid]["p"]["number"] == r["other"], r
        add(inv, (inv, "BILLED_BY", vendor), (paid, "BILLED_BY", vendor), (r["payment"], "SETTLES", paid))
    for r in results["ALREADY_PAID"]:
        add(r["invoice"], (r["payment"], "SETTLES", r["invoice"]))
    for r in results["SHARED_ACCOUNT"]:
        v, o = name_to_id[r["vendor"]], name_to_id[r["other"]]
        add(r["invoice"], (r["invoice"], "BILLED_BY", v), (v, "PAYS_TO", r["account"]), (o, "PAYS_TO", r["account"]))
    for r in results["OTHER_BATCH"]:
        add(r["invoice"], (r["invoice"], "IN_BATCH", r["batch"]))
    return paths


def build(nodes, edges, results):
    paths = reason_paths(nodes, edges, results)
    red_edges = set().union(*paths.values()) if paths else set()
    red_nodes = {x for e in red_edges for x in (e[0], e[2])}

    vis_nodes = []
    for n in nodes:
        label, p = n["labels"][0], n["p"]
        if label == "Vendor":
            text, kind = f"{p['id']}\n{p['name']}", "Vendor"
        elif label == "BankAccount":
            text, kind = p["id"], "BankAccount"
        elif label == "Payment":
            text, kind = f"{p['id']}\npaid {p['paid']}", "Payment"
        elif label == "Batch":
            text, kind = f"{p['id']}\n{p['status']}", "Batch"
        elif p["status"] == "paid":
            text, kind = f"{p['id']} (past)\n#{p['number']}  {money(p['amount'])}", "PaidInvoice"
        else:
            kind = "HeldInvoice" if p["id"] in paths else "OkInvoice"
            text = f"{p['id']}\n#{p['number']}  {money(p['amount'])}"
        node = {"id": p["id"], "label": text, "group": kind, **json.loads(json.dumps(STYLE[kind]))}
        if p["id"] in red_nodes and kind != "HeldInvoice":
            node["color"]["border"] = RED
            node["borderWidth"] = 4
        vis_nodes.append(node)

    vis_edges = []
    for e in edges:
        key = (e["src"], e["type"], e["dst"])
        hot = key in red_edges
        vis_edges.append({
            "from": e["src"], "to": e["dst"], "label": e["type"], "arrows": "to",
            "color": {"color": RED if hot else "#9ca3af"}, "width": 5 if hot else 1.5,
            "font": {"size": 30 if hot else 20, "color": RED if hot else "#6b7280",
                     "strokeWidth": 3, "bold": hot},
        })
    return vis_nodes, vis_edges, paths


def render(vis_nodes, vis_edges, paths, results) -> str:
    counts = {}
    for n in vis_nodes:
        counts[n["group"]] = counts.get(n["group"], 0) + 1
    legend = [
        ("Vendor", "Vendor", "box"), ("BankAccount", "Bank account", "diamond"),
        ("OkInvoice", "Approved invoice, passes all checks (paid)", "ellipse"),
        ("HeldInvoice", "Approved invoice, HELD by a check", "ellipse"),
        ("PaidInvoice", "Past invoice, already paid", "ellipse"), ("Payment", "Past payment", "triangle"),
        ("Batch", "Payment batch", "hexagon"),
    ]
    legend_html = "".join(
        f'<div class="lg"><span class="sw {shape}" style="background:{STYLE[k]["color"]["background"]};'
        f'border-color:{STYLE[k]["color"]["border"]}"></span>{html.escape(t)} ({counts.get(k, 0)})</div>'
        for k, t, shape in legend
    ) + f'<div class="lg"><span class="ln"></span>Reason path for a hold</div>'

    past_by_number = {n["label"].split("\n#")[1].split()[0]: n["id"] for n in vis_nodes if n["group"] == "PaidInvoice"}
    hits = []
    for heading, name in CHECKS:
        for r in results[name]:
            extra = f" (past invoice {past_by_number[r['other']]})" if name == "DUPLICATE" else ""
            hits.append(f"<li><b>{html.escape(r['invoice'])}</b> &larr; {name}: "
                        + html.escape(", ".join(f"{k}={v}" for k, v in r.items() if k != "invoice") + extra)
                        + "</li>")
    queries = "".join(
        f'<div class="q"><div class="qh">{html.escape(h)} &middot; <code>graphdb.{n}</code> '
        f'&middot; {len(results[n])} row(s)</div><pre>{html.escape(getattr(graphdb, n))}</pre></div>'
        for h, n in CHECKS
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(TITLE)}</title>
<script src="https://cdn.jsdelivr.net/npm/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>
<style>
 body{{margin:0;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:#fff;color:#111}}
 header{{display:flex;align-items:baseline;gap:24px;padding:10px 20px 4px}}
 h1{{font-size:30px;margin:0}} .sub{{color:#555;font-size:15px}}
 #wrap{{position:relative}} #graph{{height:870px;border-top:1px solid #ddd;border-bottom:1px solid #ddd}}
 #legend{{position:absolute;top:10px;left:14px;background:rgba(255,255,255,.93);border:1px solid #ddd;
   border-radius:8px;padding:8px 12px;font-size:15px}}
 #holds{{position:absolute;top:10px;right:14px;max-width:560px;background:rgba(255,255,255,.93);
   border:1px solid {RED};border-radius:8px;padding:6px 12px;font-size:14px}}
 #holds ul{{margin:4px 0;padding-left:18px}} #holds h3{{margin:2px 0;font-size:15px;color:{RED}}}
 .lg{{display:flex;align-items:center;gap:8px;margin:3px 0}}
 .sw{{display:inline-block;width:22px;height:14px;border:2px solid}} .sw.ellipse{{border-radius:50%}}
 .sw.diamond{{width:12px;height:12px;transform:rotate(45deg);margin:0 5px}} .sw.triangle{{clip-path:polygon(50% 0,100% 100%,0 100%)}}
 .sw.hexagon{{clip-path:polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%)}}
 .ln{{display:inline-block;width:24px;height:0;border-top:5px solid {RED}}}
 #queries{{display:grid;grid-template-columns:1fr 1fr;gap:6px 16px;padding:6px 20px}}
 .qh{{font-size:13px;font-weight:600}} pre{{margin:2px 0;font-size:12px;white-space:pre-wrap;background:#f6f8fa;
   border:1px solid #e5e7eb;border-radius:4px;padding:4px 6px}}
</style></head><body>
<header><h1>{html.escape(TITLE)}</h1>
<span class="sub">Seed graph <code>src/data/payrun.rl</code>, read with Relate; holds are the live results of the agent's check queries. Synthetic data, amounts in USD.</span></header>
<div id="wrap"><div id="graph"></div><div id="legend">{legend_html}</div>
<div id="holds"><h3>Held: {len(paths)} invoice(s)</h3><ul>{''.join(hits)}</ul></div></div>
<div id="queries">{queries}</div>
<script>
const nodes = new vis.DataSet({json.dumps(vis_nodes)});
const edges = new vis.DataSet({json.dumps(vis_edges)});
const net = new vis.Network(document.getElementById("graph"), {{nodes, edges}}, {{
  nodes: {{font: {{size: 42, face: "Helvetica, Arial, sans-serif", multi: false}}, margin: 8, borderWidth: 2}},
  edges: {{smooth: {{type: "continuous"}}}},
  physics: {{solver: "forceAtlas2Based", forceAtlas2Based: {{gravitationalConstant: -260, springLength: 140,
    springConstant: 0.05, avoidOverlap: 1}}, stabilization: {{iterations: 1500, fit: true}}}},
  layout: {{randomSeed: {SEED}}},
  interaction: {{hover: true}}
}});
net.once("stabilizationIterationsDone", () => {{ net.setOptions({{physics: false}}); net.fit(); }});
</script></body></html>
"""


def main() -> None:
    nodes, edges, results = read_graph(graphdb.GRAPH_FILE)
    vis_nodes, vis_edges, paths = build(nodes, edges, results)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(render(vis_nodes, vis_edges, paths, results))
    print(f"wrote {OUT.relative_to(ROOT)}: {len(vis_nodes)} nodes, {len(vis_edges)} edges, "
          f"held {sorted(paths)}")


if __name__ == "__main__":
    main()
