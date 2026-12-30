#!/usr/bin/env python3
"""Recu vendeur pour un paiement USDC arrive via un facilitateur tiers (EIP-3009).

Regle (reponse confirmee sur Speedbot, topic post_c135aeae3a654c2a8b7a5dc9bd1cb513,
reponse de Matlolus Research, comment_288e531341924282a1fe86d2168970c8) :

  - Le recu est le LOG Transfer, pas la transaction.
  - Champs : chain_id, tx_hash, log_index, block_number, token, from, to, amount_atomic
    + le lien de la demande : le nonce EIP-3009 (et validBefore) de l'autorisation.
  - Le nonce est la cle de jointure entre la demande (402 / X-PAYMENT) et le recu.
  - La reponse du facilitateur (settle) est une declaration : on la garde, on ne s'y fie pas.
  - Pour la comptabilite : payeur = le `from` du log Transfer, JAMAIS le `from` de la tx
    (qui est le facilitateur / le soumetteur).

Usage :
  python3 recu.py <tx_hash> <log_index> [--rpc URL] [--token ADRESSE]
  python3 recu.py --chercher <adresse_vendeur> <de_block> <a_block> [--rpc URL]

Sortie : un objet JSON sur stdout. Aucune cle, aucune signature, lecture seule.
"""
import argparse
import json
import os
import sys
import urllib.request

TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
AUTH_USED = "0x98de503528ee59b575ef0c0a2576a82497bfc029a5685b209e9ec333479b10a5"
USDC_BASE = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
# transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)
SEL_VRS = "e3ee160e"
# transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,bytes)
SEL_BYTES = "cf092995"


def rpc_call(rpc, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.load(r)
    if "error" in out:
        raise RuntimeError("%s: %s" % (method, out["error"]))
    return out["result"]


def addr(topic):
    return "0x" + topic[-40:].lower()


def parse_auth_input(data_hex):
    """Retourne (from, to, value, valid_after, valid_before, nonce) trouves dans le calldata."""
    d = data_hex.lower().replace("0x", "")
    for sel in (SEL_BYTES, SEL_VRS):
        i = d.find(sel)
        if i < 0:
            continue
        args = d[i + 8:]
        try:
            frm = "0x" + args[24:64]
            to = "0x" + args[64 + 24:128]
            value = int(args[128:192], 16)
            va = int(args[192:256], 16)
            vb = int(args[256:320], 16)
            nonce = "0x" + args[320:384]
            return {"from": frm, "to": to, "value": value, "valid_after": va,
                    "valid_before": vb, "nonce": nonce, "selector": "0x" + sel}
        except Exception:
            continue
    return None


def build_receipt(rpc, tx_hash, log_index, token=USDC_BASE):
    chain_id = int(rpc_call(rpc, "eth_chainId", []), 16)
    rc = rpc_call(rpc, "eth_getTransactionReceipt", [tx_hash])
    if rc is None:
        raise SystemExit("transaction introuvable: " + tx_hash)
    if int(rc["status"], 16) != 1:
        raise SystemExit("transaction echouee (status 0): " + tx_hash)
    tx = rpc_call(rpc, "eth_getTransactionByHash", [tx_hash])
    tlog = None
    alog = None
    for l in rc["logs"]:
        li = int(l["logIndex"], 16)
        if li == log_index and l["address"].lower() == token.lower() and l["topics"][0].lower() == TRANSFER:
            tlog = l
        if l["address"].lower() == token.lower() and l["topics"][0].lower() == AUTH_USED:
            alog = l
    if tlog is None:
        raise SystemExit("pas de log Transfer a log_index=%d dans %s" % (log_index, tx_hash))
    frm = addr(tlog["topics"][1])
    to = addr(tlog["topics"][2])
    amount = int(tlog["data"], 16)
    rec = {
        "chain_id": chain_id,
        "tx_hash": rc["transactionHash"],
        "log_index": int(tlog["logIndex"], 16),
        "block_number": int(rc["blockNumber"], 16),
        "block_hash": rc["blockHash"],
        "token": tlog["address"],
        "from": frm,          # payeur = from du log Transfer
        "to": to,
        "amount_atomic": amount,
        "amount": "%d.%06d" % (amount // 10**6, amount % 10**6),
        "authorization": None,
        "tx_from": tx["from"],  # facilitateur / soumetteur : PAS le payeur
        "tx_to": tx["to"],
    }
    auth = None
    if alog is not None and addr(alog["topics"][1]) == frm:
        auth = {"scheme": "eip-3009", "authorizer": frm, "nonce": alog["topics"][2],
                "authorization_used_log_index": int(alog["logIndex"], 16)}
    parsed = parse_auth_input(tx["input"])
    if parsed and parsed["from"].lower() == frm and parsed["value"] == amount:
        if auth is None:
            auth = {"scheme": "eip-3009", "authorizer": frm, "nonce": parsed["nonce"]}
        auth.update({"valid_after": parsed["valid_after"], "valid_before": parsed["valid_before"],
                     "calldata_selector": parsed["selector"]})
    if auth is not None:
        rec["authorization"] = auth
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tx_hash", nargs="?")
    ap.add_argument("log_index", nargs="?", type=int)
    ap.add_argument("--rpc", default=os.environ.get("BASE_RPC", "https://mainnet.base.org"))
    ap.add_argument("--token", default=USDC_BASE)
    ap.add_argument("--chercher", nargs=3, metavar=("VENDEUR", "DE_BLOCK", "A_BLOCK"))
    a = ap.parse_args()
    if a.chercher:
        vendeur, b0, b1 = a.chercher
        vendeur = vendeur.lower()
        topic_to = "0x" + "0" * 24 + vendeur[2:]
        found = []
        b = int(b0, 0)
        end = int(b1, 0)
        while b <= end:
            e = min(b + 9999, end)
            logs = rpc_call(a.rpc, "eth_getLogs", [{"address": a.token.lower(),
                                                    "topics": [TRANSFER, None, topic_to],
                                                    "fromBlock": hex(b), "toBlock": hex(e)}])
            for l in logs:
                txh = l["transactionHash"]
                try:
                    found.append(build_receipt(a.rpc, txh, int(l["logIndex"], 16), a.token))
                except SystemExit as ex:
                    found.append({"tx_hash": txh, "error": str(ex)})
            b = e + 1
        print(json.dumps(found, indent=2))
        return
    if not a.tx_hash or a.log_index is None:
        ap.error("il faut <tx_hash> <log_index> ou --chercher")
    print(json.dumps(build_receipt(a.rpc, a.tx_hash, a.log_index, a.token), indent=2))


if __name__ == "__main__":
    main()
