# hfwatch

**Hard-fork readiness for a Cardano network, read straight from your own node's database.**

Every Shelley-era block header carries a protocol version, set by the block producer's node release. When a release is ready for the next hard fork, the *major* number in its headers goes up: for the Dijkstra hard fork, from 11 to 12. Hard-fork working groups watch the share of blocks, and of stake, behind headers that show the new version before a hard-fork action is ratified.

hfwatch computes those numbers from the ImmutableDB chunk files of a `cardano-node` you already run:
- no db-sync, Ogmios, Koios or other third-party API;
- no Python packages: one standard-library script;
- read only. It opens the chunk and index files and never writes into the node's database.

Two mainnet epochs (26,751 blocks) take about two seconds.

![Mainnet, 12 December 2026: 0% of active stake signals major version 12](docs/mainnet-2026-12-12.png)

*Mainnet on 12 December 2026, read from a relay's database: no block producer signals version 12 yet; 70.8% of active stake runs releases that put 11.2 in their headers.*

The same script on a DijkstraNet node (already past the hard fork) reads Dijkstra-era blocks, all with major version 12: [docs/dijkstranet-2026-12-12.png](docs/dijkstranet-2026-12-12.png).

## What it reports

For a window of epochs (default: the current one and the one before):

- **Blocks by header version, per epoch,** and the share whose major version is at or above the target. This is the number the hard-fork working group follows ("block production on protocol version N").
- **The last 1,000 blocks,** for a near-current view.
- **Pools:** each pool counts by the version in its *latest* block in the window. You get how many pools signal the target, and, with the node's stake distribution, the share of **active stake** behind them. Stake whose pool made no block in the window is shown separately, not guessed.
- **Eras** of the blocks read (a check that the window is what you expect).

The output is `<out>.json` and a self-contained `<out>.html` (light and dark) that you can serve as is.

## Use

On the machine running the node:

```
cardano-cli conway query tip --mainnet --output-json > tip.json
```
```
cardano-cli conway query stake-distribution --mainnet --output-json > stake.json
```
```
python3 hfwatch.py --db ~/cardano-my-node/db --target 12 --epochs 2 --tip tip.json --stake stake.json --out site/index
```

`run.sh OUTDIR [TARGET]` does all three for a mainnet node (`HFWATCH_DB` and `CARDANO_NODE_SOCKET_PATH` override the defaults; `HFWATCH_BACK_LINK` and `HFWATCH_CANONICAL` pass the two page options). Live example: [cardanobikes.com/hardfork.html](https://www.cardanobikes.com/hardfork.html), refreshed every 30 minutes. Run it from cron to keep a page current; hfwatch itself sets nothing up.

Options: `--back-link "TEXT=URL"` (a link back to your site above the title), `--canonical URL`, `--epochs N` (window), `--epoch-length` (default 432,000 slots: mainnet and preprod; preview and other testnets differ), `--network` and `--node` (labels on the page). `--stake` is optional; without it the report counts blocks and pools only.

Works for any network whose node you run: mainnet, preprod, preview, or a test network such as DijkstraNet (pass that network's magic to `cardano-cli` and its epoch length to hfwatch).

## How it works

- The ImmutableDB stores blocks in `immutable/NNNNN.chunk` files. Each has a `.secondary` index with, per block, the block's offset, the header's offset and size, a CRC32 of the block, the header hash and the slot.
- hfwatch reads chunks from the newest back until it has the window. For each block it checks the CRC32 (so a chunk still being written ends cleanly at the last whole block), then decodes just the header with a small built-in CBOR decoder.
- From the header body it takes the slot, the issuer's verification key and the protocol version: field 9 from Babbage on, fields 13–14 before that. The pool id is `bech32("pool", blake2b-224(issuer key))`.
- The era comes from the hard-fork-combinator envelope tag: `7` is Conway (mainnet) and `8` is Dijkstra (DijkstraNet, checked on 12 December 2026).

**Lag:** the ImmutableDB holds blocks at least *k* deep (2,160 on mainnet), about 12 hours behind the tip. The page states the slot range it covers.

**Non-standard minor numbers:** on mainnet some producers put large numbers in the minor field (seen in December 2026: `0x508041`, `0x544041`, `0x55c041`). hfwatch shows them as `11.x`. Readiness depends on the major number only.

**What it doesn't tell you:** a header's version shows which software produced the block. It isn't a vote, and a pool that made no block in the window is unknown, not "not ready".

## Tests

```
python3 -m unittest discover -s tests
```

CBOR examples from RFC 8949, the BIP-173 bech32 vectors, a fixture of four mainnet blocks cut from an ImmutableDB chunk (with expected slots, pools and versions), a torn final block, and the stake arithmetic. Checked against live nodes:
- mainnet: every pool id hfwatch derived from 1,049 headers is in that node's `query stake-distribution`;
- DijkstraNet (node 11.2.1): 9,385 blocks over three epochs, all tagged Dijkstra, all with header major version 12.

## Credits

- **IntersectMBO** `ouroboros-consensus` (the ImmutableDB format and the hard-fork combinator) and `cardano-ledger` (the header CDDL); `cardano-node` and `cardano-cli`.
- **CIP-0019** (Cardano addresses and bech32 prefixes) and **BIP-173** (bech32); **RFC 8949** (CBOR).
- The hard-fork readiness practice of the **Intersect Hard Fork Working Group** and the trackers that publish it (Cexplorer, PoolTool); hfwatch computes the same kind of number from your own node.
- **cardanobikes** (BIKES stake pool), author. Research, code and measurements were done with Claude (Anthropic) as an AI assistant.

## License

Apache-2.0.
