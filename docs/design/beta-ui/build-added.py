"""Build the brought-back screens: v6's pages with added.css, added.js, the added scenarios, data and prototype actions inlined (local mockups only)."""

import pathlib

d = pathlib.Path(__file__).resolve().parent
r = lambda p: (d / p).read_text()
parts = {
    "<!--CSS-->": r("src/app.css") + r("src/added.css"),
    "<!--JS-->": r("src/app.js") + r("src/added.js"),
    "<!--SCENES-->": r("src/scenes.js")
    + r("src/added-scenes.js")
    + r("src/holds-scenes.js"),
    "<!--DATA-->": r("meta-gen.js") + r("data-v5.js") + r("data-added.js"),
    "<!--PROTO-->": r("src/added-proto.js"),
}
for name, out in [
    ("added-board", "added-board"),
    ("board", "shelf-v6"),
    ("prototype", "prototype"),
    ("stress", "stress"),
    ("screen", "screen"),
]:
    html = r(f"src/{name}.html")
    for k, v in parts.items():
        html = html.replace(k, v)
    (d / f"{out}.html").write_text(html)
    print(out, len(html) // 1024, "KB")
