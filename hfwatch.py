#!/usr/bin/env python3
"""hfwatch: hard-fork readiness of a Cardano network, read straight from your own node's database.

Every Shelley-era block header carries the protocol version its producer's node software supports
(the "major" number goes up when a release is ready for the next hard fork). Hard-fork working
groups watch the share of blocks, and of stake, behind headers that show the new version.
hfwatch computes those numbers from the ImmutableDB chunk files of a cardano-node you already run:
no db-sync, no Ogmios, no third-party API, no Python packages. It only reads; it never writes into
the node's database.

    hfwatch.py --db ~/cardano-my-node/db --target 12 --epochs 2 \\
               --stake stake.json --tip tip.json --out site/hf

  --db       the node's database directory (it reads db/immutable/*.chunk and *.secondary)
  --target   the protocol major version that means "ready" (12 for Dijkstra)
  --epochs   how many epochs back to read (the current, partly finished epoch counts as one)
  --tip      output of `cardano-cli conway query tip --output-json` (epoch, slot, slotInEpoch)
  --stake    output of `cardano-cli conway query stake-distribution --output-json` (optional:
             adds stake weighting; without it the report counts blocks and pools only)
  --epoch-length  slots per epoch (default 432000, mainnet and preprod)
  --out      writes <out>.json and <out>.html

The ImmutableDB holds blocks older than k (2,160 on mainnet, about 12 hours), so the newest
half day is not in the report; the report says up to which slot it reaches.
"""
import argparse, glob, hashlib, html, json, os, struct, sys, time, zlib
from collections import Counter, defaultdict

# ---- a minimal CBOR decoder (enough for block headers) ----
class CBORError(ValueError):
    pass

def cbor_decode(buf, i=0, depth=0):
    """Decode one CBOR item at buf[i:]. Returns (value, next_index). Indefinite lengths supported."""
    if depth > 64: raise CBORError("too deep")
    if i >= len(buf): raise CBORError("truncated")
    ib = buf[i]; mt, ai = ib >> 5, ib & 31; i += 1
    if ai < 24: arg = ai
    elif ai == 24: arg = buf[i]; i += 1
    elif ai == 25: arg = struct.unpack_from(">H", buf, i)[0]; i += 2
    elif ai == 26: arg = struct.unpack_from(">I", buf, i)[0]; i += 4
    elif ai == 27: arg = struct.unpack_from(">Q", buf, i)[0]; i += 8
    elif ai == 31: arg = None
    else: raise CBORError(f"reserved additional info {ai}")
    if mt == 0: return arg, i
    if mt == 1: return -1 - arg, i
    if mt in (2, 3):
        if arg is None:                                   # indefinite: chunks until 0xff
            parts = []
            while buf[i] != 0xFF:
                p, i = cbor_decode(buf, i, depth + 1); parts.append(p)
            i += 1
            out = b"".join(p if isinstance(p, bytes) else p.encode() for p in parts)
            return (out if mt == 2 else out.decode()), i
        if i + arg > len(buf): raise CBORError("truncated string")
        s = bytes(buf[i:i + arg]); i += arg
        return (s if mt == 2 else s.decode("utf-8", "replace")), i
    if mt == 4:
        out = []
        if arg is None:
            while buf[i] != 0xFF:
                v, i = cbor_decode(buf, i, depth + 1); out.append(v)
            return out, i + 1
        for _ in range(arg):
            v, i = cbor_decode(buf, i, depth + 1); out.append(v)
        return out, i
    if mt == 5:
        out = {}
        n = 0
        while (arg is None and buf[i] != 0xFF) or (arg is not None and n < arg):
            k, i = cbor_decode(buf, i, depth + 1); v, i = cbor_decode(buf, i, depth + 1)
            out[k if not isinstance(k, (list, dict)) else repr(k)] = v; n += 1
        return out, (i + 1 if arg is None else i)
    if mt == 6:                                           # tag: return the tagged value
        return cbor_decode(buf, i, depth + 1)
    if mt == 7:
        if ai == 20: return False, i
        if ai == 21: return True, i
        if ai in (22, 23): return None, i
        if ai == 25: return struct.unpack_from(">e", buf, i - 2)[0], i
        if ai == 26: return struct.unpack_from(">f", buf, i - 4)[0], i
        if ai == 27: return struct.unpack_from(">d", buf, i - 8)[0], i
        return arg, i
    raise CBORError("unreachable")

# ---- bech32 (BIP-173), for pool ids ----
B32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
def _polymod(vals):
    g = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]; chk = 1
    for v in vals:
        b = chk >> 25; chk = (chk & 0x1ffffff) << 5 ^ v
        for k in range(5): chk ^= g[k] if (b >> k) & 1 else 0
    return chk
def bech32(hrp, data):
    acc, bits, out = 0, 0, []
    for b in data:
        acc = (acc << 8) | b; bits += 8
        while bits >= 5: bits -= 5; out.append((acc >> bits) & 31)
    if bits: out.append((acc << (5 - bits)) & 31)
    hx = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    pm = _polymod(hx + out + [0] * 6) ^ 1
    return hrp + "1" + "".join(B32[d] for d in out + [(pm >> 5 * (5 - k)) & 31 for k in range(6)])

def pool_id(issuer_vkey):
    return bech32("pool", hashlib.blake2b(issuer_vkey, digest_size=28).digest())

# ---- ImmutableDB ----
SEC = struct.Struct(">QHHI32sQ")      # block offset, header offset, header size, CRC32, header hash, slot/epoch

# Hard-fork-combinator tags of the block envelope [tag, block]
ERAS = {0: "Byron EBB", 1: "Byron", 2: "Shelley", 3: "Allegra", 4: "Mary", 5: "Alonzo", 6: "Babbage", 7: "Conway", 8: "Dijkstra"}

def parse_header(raw):
    """Shelley-family header -> (block_no, slot, issuer_vkey, (major, minor)). None for Byron."""
    h, _ = cbor_decode(raw)
    if not (isinstance(h, list) and len(h) == 2 and isinstance(h[0], list)): return None
    body = h[0]
    if len(body) < 10 or not isinstance(body[3], bytes): return None
    if isinstance(body[8], list) and isinstance(body[9], list):          # Babbage and later
        pv = body[9]
    else:                                                                # Shelley to Alonzo: flat fields
        if len(body) < 15: return None
        pv = body[13:15]
    return body[0], body[1], body[3], (int(pv[0]), int(pv[1]))

def chunk_blocks(chunk_path):
    """Yield (slot, block_no, era, pool, version) for every Shelley-family block in one chunk."""
    sec_path = chunk_path[:-len(".chunk")] + ".secondary"
    try:
        sec = open(sec_path, "rb").read()
        data = open(chunk_path, "rb").read()
    except FileNotFoundError:
        return
    n = len(sec) // SEC.size
    ents = [SEC.unpack_from(sec, k * SEC.size) for k in range(n)]
    for k, (boff, hoff, hsize, crc, _hh, _slot) in enumerate(ents):
        end = ents[k + 1][0] if k + 1 < n else len(data)
        if end > len(data) or zlib.crc32(data[boff:end]) != crc:
            break                                         # a block not completely written yet (or damaged): stop
        era = data[boff + 1] if data[boff] == 0x82 else None
        try:
            h = parse_header(data[boff + hoff: boff + hoff + hsize])
        except (CBORError, IndexError, struct.error, ValueError):
            continue
        if h is None: continue
        block_no, slot, vkey, pv = h
        yield slot, block_no, ERAS.get(era, str(era)), pool_id(vkey), pv

def first_slot(chunk_path):
    for b in chunk_blocks(chunk_path):
        return b[0]
    return None

def read_window(db, start_slot):
    """Blocks with slot >= start_slot, newest chunks first until a chunk starts before the window."""
    chunks = sorted(glob.glob(os.path.join(db, "immutable", "*.chunk")))
    picked = []
    for c in reversed(chunks):
        picked.append(c)
        s = first_slot(c)
        if s is not None and s < start_slot: break
    out = []
    for c in reversed(picked):
        out.extend(b for b in chunk_blocks(c) if b[0] >= start_slot)
    return out

# ---- report ----
def load_stake(path):
    if not path: return None
    d = json.load(open(path))
    st = {}
    for p, v in d.items():
        if isinstance(v, dict) and "numerator" in v:
            st[p] = v["numerator"] / v["denominator"]
        elif isinstance(v, (int, float)):
            st[p] = float(v)
        elif isinstance(v, dict) and "stake" in v:
            st[p] = float(v["stake"])
    return st

def summarize(blocks, target, stake, epoch_of):
    # Some producers put a large non-standard number in the minor field (seen on mainnet in Dec 2026:
    # 0x508041, 0x544041, 0x55c041). Those are grouped as "<major>.x"; the major is what counts.
    vstr = lambda pv: f"{pv[0]}.{pv[1]}" if pv[1] < 1000 else f"{pv[0]}.x"
    by_epoch = defaultdict(Counter)
    last = {}                                             # pool -> (slot, version) of its latest block
    eras = Counter()
    for slot, _bn, era, pool, pv in blocks:
        by_epoch[epoch_of(slot)][vstr(pv)] += 1
        eras[era] += 1
        if pool not in last or slot > last[pool][0]: last[pool] = (slot, pv)
    epochs = []
    for e in sorted(by_epoch):
        c = by_epoch[e]; tot = sum(c.values())
        ready = sum(n for v, n in c.items() if int(v.split(".")[0]) >= target)
        epochs.append(dict(epoch=e, blocks=tot, versions=dict(sorted(c.items())), ready_blocks=ready,
                           ready_share=ready / tot if tot else None))
    recent = blocks[-1000:]
    rc = Counter(vstr(b[4]) for b in recent)
    pools_ready = [p for p, (_, pv) in last.items() if pv[0] >= target]
    out = dict(target_major=target, blocks=len(blocks),
               first_slot=blocks[0][0] if blocks else None, last_slot=blocks[-1][0] if blocks else None,
               epochs=epochs,
               last_1000_blocks=dict(versions=dict(sorted(rc.items())),
                                     ready_share=sum(n for v, n in rc.items() if int(v.split(".")[0]) >= target) / max(1, len(recent))),
               eras=dict(eras), pools_seen=len(last), pools_ready=len(pools_ready),
               pool_versions=dict(sorted(Counter(vstr(pv) for _, pv in last.values()).items())))
    if stake is not None:
        total = sum(stake.values())
        seen = sum(stake.get(p, 0) for p in last)
        ready = sum(stake.get(p, 0) for p in pools_ready)
        by_v = Counter()
        for p, (_, pv) in last.items(): by_v[vstr(pv)] += stake.get(p, 0)
        out["stake"] = dict(
            note="active stake (cardano-cli query stake-distribution); a pool counts by the version in its latest block in the window",
            ready_share_of_all=ready / total if total else None,
            ready_share_of_seen=ready / seen if seen else None,
            seen_share=seen / total if total else None,
            by_version={v: s / total for v, s in sorted(by_v.items())},
            unseen_share=(total - seen) / total if total else None)
    return out

def pct(x):
    if x is None: return "–"
    if 0 < x < 0.0005: return "<0.1%"
    return f"{100 * x:.1f}%"

def render_html(r, meta):
    e = html.escape
    rows = "".join(
        f"<tr><td>{x['epoch']}</td><td class=n>{x['blocks']:,}</td><td class=n><b>{pct(x['ready_share'])}</b></td>"
        f"<td>{e(', '.join(f'{v}: {n:,}' for v, n in x['versions'].items()))}</td></tr>" for x in r["epochs"])
    st = r.get("stake")
    stake_rows = ""
    if st:
        stake_rows = "".join(f"<tr><td>{e(v)}</td><td class=n>{pct(s)}</td></tr>" for v, s in st["by_version"].items())
        stake_rows += f"<tr><td>no block in window</td><td class=n>{pct(st['unseen_share'])}</td></tr>"
    headline = st["ready_share_of_all"] if st else r["epochs"][-1]["ready_share"] if r["epochs"] else None
    head_label = "of active stake behind pools whose latest block signals" if st else "of blocks this epoch signal"
    bar = ""
    if st:
        ready_w = 100 * (st["ready_share_of_all"] or 0); unseen_w = 100 * (st["unseen_share"] or 0)
        bar = (f'<div class=bar role=img aria-label="{pct(st["ready_share_of_all"])} ready, {pct(st["unseen_share"])} unseen">'
               f'<span class=ready style="width:{ready_w:.2f}%"></span><span class=gap></span>'
               f'<span class=old style="width:{max(0, 100 - ready_w - unseen_w):.2f}%"></span><span class=gap></span>'
               f'<span class=unseen style="width:{unseen_w:.2f}%"></span></div>'
               f'<p class=legend><span class="sw ready"></span>major ≥ {r["target_major"]} '
               f'<span class="sw old"></span>older <span class="sw unseen"></span>no block in window</p>')
    return f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{e(meta['network'])} hard-fork readiness · hfwatch</title>{('<link rel=canonical href="' + e(meta['canonical']) + '">') if meta.get('canonical') else ''}
<style>
:root{{--bg:#fbfaf7;--fg:#1d1d1b;--mut:#6b6a66;--line:#e3e1db;--ready:#1f7a5c;--old:#c9a227;--unseen:#b9b6ad}}
@media (prefers-color-scheme:dark){{:root{{--bg:#16171a;--fg:#ecebe6;--mut:#a3a19b;--line:#2c2d31;--ready:#3fb38b;--old:#d9b443;--unseen:#55565c}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}}
main{{max-width:780px;margin:0 auto;padding:32px 20px 48px}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:var(--mut);margin:0 0 28px}}
.big{{font-size:56px;font-weight:650;letter-spacing:-1px;line-height:1}} .big small{{display:block;font-size:15px;font-weight:400;color:var(--mut);letter-spacing:0;margin-top:8px}}
.bar{{display:flex;height:14px;margin:22px 0 8px;border-radius:4px;overflow:hidden}}
.bar span.gap{{width:2px;background:var(--bg)}} .ready{{background:var(--ready)}} .old{{background:var(--old)}} .unseen{{background:var(--unseen)}}
.legend{{color:var(--mut);font-size:14px;margin:0 0 28px}} .sw{{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}} .legend .sw:first-child{{margin-left:0}}
table{{border-collapse:collapse;width:100%;margin:8px 0 28px;font-size:15px}} th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line)}} th{{color:var(--mut);font-weight:500}} td.n{{text-align:right;font-variant-numeric:tabular-nums}}
h2{{font-size:16px;margin:28px 0 4px}} .back{{margin:0 0 18px;font-size:14px}} a{{color:inherit}} p.note{{color:var(--mut);font-size:14px}} code{{font-size:13px}}
</style></head><body><main>
{('<p class=back><a href="' + e(meta['back_href']) + '">← ' + e(meta['back_text']) + '</a></p>') if meta.get('back_href') else ''}
<h1>{e(meta['network'])}: ready for protocol version {r['target_major']}?</h1>
<p class=sub>Read from the immutable database of a {e(meta['node'])} node · generated {e(meta['generated'])}</p>
<div class=big>{pct(headline)}<small>{head_label} major version {r['target_major']} or higher</small></div>
{bar}
<h2>Blocks by header protocol version</h2>
<table><tr><th>Epoch</th><th class=n>Blocks</th><th class=n>Ready</th><th>Versions</th></tr>{rows}</table>
<p class=note>Last 1,000 blocks: {pct(r['last_1000_blocks']['ready_share'])} ready ({e(', '.join(f'{v}: {n}' for v, n in r['last_1000_blocks']['versions'].items()))}).
{r['pools_ready']:,} of {r['pools_seen']:,} pools that made a block in the window signal version {r['target_major']} or higher in their latest block.</p>
{('<h2>Active stake by the version in each pool&#39;s latest block</h2><table><tr><th>Version</th><th class=n>Stake</th></tr>' + stake_rows + '</table>') if st else ''}
<p class=note>Window: slots {r['first_slot']:,} to {r['last_slot']:,} ({r['blocks']:,} blocks). The immutable database trails the tip by about k blocks (12 hours on mainnet).
Versions shown as <code>N.x</code> carry a non-standard minor number. A header's protocol version is set by the producer's node release, so it shows which software produced the block, not how the pool will vote.
Made with <a href="https://github.com/cardanobikes/cardano-hfwatch">hfwatch</a>.</p>
</main></body></html>"""

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True); ap.add_argument("--target", type=int, required=True)
    ap.add_argument("--epochs", type=int, default=2); ap.add_argument("--tip", required=True)
    ap.add_argument("--stake"); ap.add_argument("--epoch-length", type=int, default=432000)
    ap.add_argument("--network", default="mainnet"); ap.add_argument("--node", default="cardano-node")
    ap.add_argument("--out", required=True)
    ap.add_argument("--back-link", help="TEXT=URL: a link back to your site above the title")
    ap.add_argument("--canonical", help="the page's public URL")
    a = ap.parse_args()
    tip = json.load(open(a.tip))
    epoch_start = tip["slot"] - tip["slotInEpoch"]
    start = epoch_start - (a.epochs - 1) * a.epoch_length
    epoch_of = lambda s: tip["epoch"] + (s - epoch_start) // a.epoch_length
    t0 = time.time()
    blocks = read_window(os.path.expanduser(a.db), start)
    if not blocks: sys.exit("no blocks found in the window: check --db and --tip")
    r = summarize(blocks, a.target, load_stake(a.stake), epoch_of)
    meta = dict(network=a.network, node=a.node, generated=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                tip=dict(epoch=tip["epoch"], slot=tip["slot"]), seconds=round(time.time() - t0, 1))
    if a.back_link and "=" in a.back_link:
        meta["back_text"], meta["back_href"] = a.back_link.split("=", 1)
    if a.canonical: meta["canonical"] = a.canonical
    r["meta"] = meta
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(r, open(a.out + ".json", "w"), indent=1)
    open(a.out + ".html", "w").write(render_html(r, meta))
    print(f"{len(blocks):,} blocks, slots {r['first_slot']}-{r['last_slot']}, read in {meta['seconds']}s -> {a.out}.html")

if __name__ == "__main__":
    main()
