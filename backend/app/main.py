import pathlib
import re
from collections import Counter

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import trace as trace_mod
from attribution import _TAGS, attribute

app = FastAPI(title="ChainBreach Wallet Attribution API")

FRONTEND_DIR = pathlib.Path(__file__).parent.parent.parent / "frontend"

MAX_BATCH_SIZE = 15
SUPPORTED_CHAINS = {"btc", "eth"}

# The address becomes part of an explorer URL and a fixture file name, so only
# characters that real addresses use are allowed (base58 or bech32, and 0x hex).
ADDRESS_FORMAT = {
    "btc": re.compile(r"(?:[13][1-9A-HJ-NP-Za-km-z]{24,34}|(?:bc1|BC1)[0-9A-Za-z]{8,87})"),
    "eth": re.compile(r"0[xX][0-9a-fA-F]{40}"),
}


def is_address(address: str, chain: str) -> bool:
    return ADDRESS_FORMAT[chain].fullmatch(address) is not None

SAMPLE_ADDRESSES = {
    "btc": {
        "1KVUqmhw1X5AEXcKSFcDrkzVsApebVNjqA": "Real 2014 deposit into a known exchange (C-Cex.com) — expect a match.",
        "1BfRMjJsX3154EoDWgXqW9Jf4kzqfKQHnp": "Real wallet with no known VASP counterparties — expect no match.",
        "16ftSEQ4ctQFDtVZiUBusQUjRrGhM3JYwe": "Binance hot wallet — expect a list of 2 linked VASPs (Binance + Bybit).",
        "12qTdZHx6f77aQ74CPCZGSY47VaRwYjVD8": "Huobi reserve wallet — expect a high-confidence single match.",
        "1GGZmvCeQ11ermqXffroYBoj4uad7FgrG3": "Known Locky ransomware wallet — expect a flagged, high-risk match.",
    },
    "eth": {
        "0x048f28f1a5cbc3f62f077625808E0e9903fe7706": "Real wallet that deposited into Binance's cold wallet — expect a match.",
        "0xeA5b5f01e5aC77f132E9135406cE1552bb0C1d43": "Real wallet with no known VASP counterparties — expect no match.",
        "0x6fb624b48d9299674022a23d92515e76ba880113": "Exchange hub wallet — expect a list of 2 linked VASPs (Binance + OKX).",
        "0x2eed6a08fb89a5cd111efa33f8dca46cfbeb370f": "Deribit reserve wallet — expect a strong single-exchange match.",
        "0x07687e702b410fa43f4cb4af7fa097918ffd2730": "Known Tornado Cash mixer wallet — expect a flagged, high-risk match.",
    },
}


class AttributeRequest(BaseModel):
    address: str
    force_sample: bool = False
    chain: str = "btc"


class BatchAttributeRequest(BaseModel):
    addresses: list[str]
    force_sample: bool = False
    chain: str = "btc"


NO_DATA = "no transaction data available (live lookup failed and no sample exists)"


class NoDataError(Exception):
    """There is nothing to analyse for this address."""


def run_attribution(
    address: str, force_sample: bool, max_hops: int = trace_mod.MAX_HOPS, chain: str = "btc"
) -> dict:
    if chain == "eth":
        address = address.lower()
    trace_result = trace_mod.trace(address, force_sample, _TAGS, max_hops=max_hops, chain=chain)
    if trace_result.target_source is None:
        raise NoDataError(NO_DATA)

    result = attribute(address, trace_result.relations)
    result["data_source"] = trace_result.target_source
    result["tx_count_analyzed"] = trace_result.target_tx_count
    result["addresses_traced"] = trace_result.addresses_traced
    result["hops"] = max_hops
    result["chain"] = chain
    return result


@app.get("/api/stats")
def get_stats():
    categories = Counter(v.get("category") or "unlabeled" for v in _TAGS.values())
    actors = {v.get("actor") for v in _TAGS.values() if v.get("actor")}
    by_currency = Counter(v.get("currency") or "unknown" for v in _TAGS.values())
    return {
        "tagged_addresses": len(_TAGS),
        "distinct_actors": len(actors),
        "categories": categories.most_common(),
        "by_currency": dict(by_currency),
    }


@app.get("/api/samples")
def get_samples(chain: str = "btc"):
    if chain not in SUPPORTED_CHAINS:
        raise HTTPException(status_code=400, detail=f"unsupported chain: {chain}")
    return [
        {"address": addr, "description": desc}
        for addr, desc in SAMPLE_ADDRESSES[chain].items()
    ]


@app.post("/api/attribute")
def post_attribute(req: AttributeRequest):
    address = req.address.strip()
    if not address:
        raise HTTPException(status_code=400, detail="address is required")
    if req.chain not in SUPPORTED_CHAINS:
        raise HTTPException(status_code=400, detail=f"unsupported chain: {req.chain}")
    if not is_address(address, req.chain):
        raise HTTPException(status_code=400, detail=f"not a valid {req.chain.upper()} address")

    try:
        return run_attribution(address, req.force_sample, chain=req.chain)
    except NoDataError:
        raise HTTPException(status_code=404, detail=NO_DATA)


@app.post("/api/attribute/batch")
def post_attribute_batch(req: BatchAttributeRequest):
    addresses = [a.strip() for a in req.addresses if a.strip()]
    if not addresses:
        raise HTTPException(status_code=400, detail="at least one address is required")
    if len(addresses) > MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"batch limited to {MAX_BATCH_SIZE} addresses per request (got {len(addresses)})",
        )
    if req.chain not in SUPPORTED_CHAINS:
        raise HTTPException(status_code=400, detail=f"unsupported chain: {req.chain}")

    results = []
    for address in addresses:
        if not is_address(address, req.chain):
            results.append({"address": address, "ok": False, "error": f"not a valid {req.chain.upper()} address"})
            continue
        try:
            result = run_attribution(address, req.force_sample, max_hops=1, chain=req.chain)
            top = result["candidates"][0] if result["candidates"] else None
            results.append(
                {
                    "address": address,
                    "ok": True,
                    "data_source": result["data_source"],
                    "tx_count_analyzed": result["tx_count_analyzed"],
                    "top_candidate": top,
                    "candidate_count": len(result["candidates"]),
                }
            )
        except NoDataError:
            results.append({"address": address, "ok": False, "error": NO_DATA})

    return {"results": results}


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
