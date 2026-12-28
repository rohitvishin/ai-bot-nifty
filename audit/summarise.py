import json, collections
d = json.load(open("audit/replay_result.json"))
def stats(label, sel):
    w=[o for o in sel if o["win"]]; l=[o for o in sel if not o["win"]]
    print(f"{label:34} n={len(sel):2} wins={len(w)} losses={len(l)} netR={sum(o['R'] for o in sel):6.2f}")
print("== all 25 as traded"); stats("traded", d)
ev=[o for o in d if o["old"]]; print("not reproducible:", [o["id"] for o in d if not o["old"]])
for mode in ("old","new"):
    blocked=[o for o in ev if o[mode]["rej"] or o[mode]["miss"]]
    kept=[o for o in ev if not(o[mode]["rej"] or o[mode]["miss"])]
    print(f"== leg rule {mode}")
    stats(" blocked by hard rejects", blocked); stats(" kept", kept)
    mat=[o for o in kept if o[mode]["leg"] in ("MATURE","EXHAUSTED")]
    stats(" kept but MATURE (score penalty)", mat)
    clean=[o for o in kept if o[mode]["leg"] not in ("MATURE","EXHAUSTED")]
    stats(" kept and not mature", clean)
print("== reject reasons (new rule)")
c=collections.Counter()
for o in ev:
    for r in o["new"]["rej"]:
        c[r.split(":")[0].split(";")[0][:45] if "room" not in r[:20] else "insufficient room"]+=1
for k,v in c.most_common(): print(v,k)
print("== kept under new rule")
for o in ev:
    if not (o["new"]["rej"] or o["new"]["miss"]): print(o["id"],o["t"],"W" if o["win"] else "L",o["R"],o["new"]["leg"],o["new"]["room"],o["new"]["mtf"],o["new"]["cls"])
