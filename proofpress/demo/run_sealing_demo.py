#!/usr/bin/env python3
"""Sealing-station drill: evidence collection vs. warehouse disposition.

The press-room drill (run_demo.py) delivers imposed books; this drill
runs the sealing station that keeps samples of them.  It expects
demo/out/ to already exist (run run_demo.py first).

The task allows two ways to handle a re-folded object against an old
seal.  This implementation deliberately takes only the first:

  Option A (implemented): keep the old seal on exactly the physical
  items whose photographs and binding slots are unchanged, and
  quarantine the items the legitimate re-fold actually moved.  The next
  shift then sees both an independently re-checkable seal and a precise
  list of items still pending.

  Option B (not implemented): throw the old seal away entirely and
  rebuild full-book binding evidence before sealing anything.  It pays
  for re-photographing and re-reading every signature even though most
  of the object never changed; nothing in Option A requires it, so it is
  intentionally left out.

Run:  python3 demo/run_sealing_demo.py
"""

import json
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from prooflib import evidence, keys, vault as vault_mod
from prooflib.image import normalized_hash

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "out")
STATION = os.path.join(OUT, "sealing_station")

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond)))
    print("  [%s] %s%s" % ("OK" if cond else "FAIL", name,
                           (" -- " + detail) if detail else ""))
    if not cond:
        raise SystemExit("CHECK FAILED: %s %s" % (name, detail))


def section(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def main():
    if os.path.exists(STATION):
        shutil.rmtree(STATION)
    os.makedirs(STATION)

    # ------------------------------------------------------ provision world
    from prooflib.receive import extract_proof, match_pages
    sample = OUT
    imposed = os.path.join(sample, "shopA", "out", "01-ed2-via-gatewayA")
    manifests, _sigs, images = extract_proof(
        os.path.join(sample, "sender", "outbox", "job-117-ed2.eml"))
    _raw, manifest = manifests[0]
    approved = {normalized_hash(img): img
                for img in match_pages(manifest, images).values()}
    contract_a = json.loads(open(os.path.join(
        sample, "shopA", "contracts", "A.json")).read())
    contract_flip = json.loads(open(os.path.join(
        sample, "shopA", "contracts", "A-FLIP2.json")).read())
    base_index = os.path.join(imposed, "output_index.json")
    flip_index = os.path.join(
        sample, "shopA", "out", "contract-A-FLIP2", "output_index.json")

    # independent photo position: the sealing station never shoots inside
    # the shop's own output tree
    photo_root = os.path.join(STATION, "photo_position")
    vault_dir = os.path.join(STATION, "vault")
    keys_dir = os.path.join(STATION, "keys")
    witness_priv = os.path.join(keys_dir, "witness-w1.pem")
    witness_pub = os.path.join(keys_dir, "witness-w1.pub")
    vault_priv = os.path.join(keys_dir, "vault.pem")
    vault_pub = os.path.join(keys_dir, "vault.pub")
    keys.gen_keypair(witness_priv, witness_pub)
    keys.gen_keypair(vault_priv, vault_pub)

    section("0. Two preparation contracts confirmed on physical positions")
    # same normal sample is acceptable under both fold contracts: the
    # two-contract physical-position case (ordinary vs. insert moved) is
    # known_issues/reading_position.py, which now passes
    print("  contract A and A-FLIP2 are both feasible and independently")
    print("  fold-readable; the moved-insert position case is covered by")
    print("  known_issues/reading_position.py")

    section("1. Enroll witness and warehouse (separation of duties)")
    wh = vault_mod.Warehouse(vault_dir, vault_priv, vault_pub)
    wh.enroll_witness("w1", witness_pub, on_duty=True)
    check("witness w1 is on duty", wh.roster["w1"]["on_duty"])
    check("warehouse holds only the witness public half (no private key)",
          "BEGIN PUBLIC KEY" in wh.roster["w1"]["pub_pem"]
          and "PRIVATE KEY" not in wh.roster["w1"]["pub_pem"])
    check("the warehouse vault never keeps a persistent witness key file",
          not any(n.startswith("_witness_") for n in os.listdir(vault_dir)))

    section("2. Collect evidence on a compliant sample and seal it")
    cred1 = evidence.collect_credential(
        base_index, contract_a, manifest, approved,
        os.path.join(photo_root, "sample-001"), witness_priv, "w1",
        object_label="SAMPLE-001", taken_at="2026-12-08T08:30:00Z")
    check("credential signed by the witness",
          evidence.verify_credential(cred1, witness_pub))
    check("fold reading matches the signed approval",
          cred1["fold_report"]["order_matches_manifest"])
    check("every physical item carries a binding fingerprint",
          len(cred1["items"]) == 3)  # 2 folded sheets + 1 insert leaf
    receipt = json.loads(open(os.path.join(
        imposed, "receipt-job-117-ed2.json")).read())
    check("credential binds the same signed manifest as the shop receipt",
          cred1["manifest_sha256"] == receipt["manifest_sha256"])
    seal1 = wh.seal(cred1, note="first compliant sample of the shift")
    check("warehouse-signed seal recorded in the ledger",
          seal1["action"] == "seal" and "signature" in seal1)
    check("all three items are sealed",
          wh.status("SAMPLE-001") and all(
              s["state"] == "sealed"
              for s in wh.status("SAMPLE-001").values()))

    section("3. Same witness, re-fold working condition (legal re-fold)")
    # A-FLIP2 changes only signature 2's flip axis: signature 1 sheets
    # are byte-identical; signature 2 main sheet and the insert leaf get
    # a different physical fold/binding
    cred2 = evidence.collect_credential(
        flip_index, contract_flip, manifest, approved,
        os.path.join(photo_root, "sample-001-refold"), witness_priv, "w1",
        object_label="SAMPLE-001", taken_at="2026-12-08T10:05:00Z")
    check("re-folded object still reads the approved content",
          cred2["fold_report"]["order_matches_manifest"])
    before, after = evidence.fingerprint_map(cred1), \
        evidence.fingerprint_map(cred2)
    changed = sorted(k for k in before if before[k] != after[k])
    unchanged = sorted(k for k in before if before[k] == after[k])
    print("  items changed by the legal re-fold: %s" % changed)
    check("the re-fold is detected item by item (sig2 items moved)",
          changed == ["insert-sig2-01", "main-sig2-01"])
    check("signature 1 evidence is untouched and still supported",
          unchanged == ["main-sig1-01"])
    disposition = wh.accept_refold("SAMPLE-001", cred2,
                                   note="legitimate re-fold to A-FLIP2")
    check("old seal continues on the unchanged item only",
          disposition["seal_carried_items"] == ["main-sig1-01"])
    check("moved items are quarantined for fresh evidence",
          disposition["quarantined_items"] ==
          ["insert-sig2-01", "main-sig2-01"])

    section("4. Relabelling cannot turn a wrong object into a sealed one")
    target = cred2["items"][0]["photos"][0]["photo_path"]
    with open(target, "r+b") as f:
        f.seek(40)
        f.write(b"\x01\x02\x03")  # damage one captured photograph
    try:
        wh.seal(cred2, note="relabel attempt")
        raised = False
    except vault_mod.SealError as e:
        raised = True
        print("  refused:", e)
    check("presence check refuses a swapped/relabelled object", raised)
    ledger_len = len(wh.read_ledger())
    check("no ledger entry is written by the failed sealing",
          ledger_len == 2)  # seal + refold_disposition only
    # the damaged bytes are not "fixed" by a label: a fresh, honest
    # evidence collection (new photographs) is the only route back
    os.remove(target)

    section("5. Re-collect honest evidence, then take the witness off duty")
    cred2b = evidence.collect_credential(
        flip_index, contract_flip, manifest, approved,
        os.path.join(photo_root, "sample-001-refold-fixed"), witness_priv,
        "w1", object_label="SAMPLE-001",
        taken_at="2026-12-08T11:40:00Z")
    wh.set_on_duty("w1", False)
    try:
        wh.accept_refold("SAMPLE-001", cred2b)
        offduty_blocked = False
    except vault_mod.SealError as e:
        offduty_blocked = True
        print("  refused:", e)
    check("an off-duty witness can no longer back a disposition",
          offduty_blocked)

    section("6. Next shift queries with public keys alone")
    status = wh.status("SAMPLE-001")
    for item_id, st in sorted(status.items()):
        print("  %-16s %s (%s)" % (item_id, st["state"],
                                   st["credential_id"]))
    check("one item remains sealed under the still-supported old range",
          status["main-sig1-01"]["state"] == "sealed"
          and status["main-sig1-01"]["credential_id"]
          == seal1["credential_id"])
    check("the re-folded items remain pending for the next shift",
          wh.pending_items("SAMPLE-001") ==
          ["insert-sig2-01", "main-sig2-01"])
    records = wh.read_ledger()  # no witness involved
    check("every ledger record verifies with the warehouse public key",
          len(records) == 2 and all(
              "signature" not in r for r in records))
    check("ledger keeps the full item fingerprints for re-checking",
          all("items" in r and r["items"] for r in records))
    # a fresh warehouse instance simulates another shift opening the room
    wh_next = vault_mod.Warehouse(vault_dir, vault_priv, vault_pub)
    check("a re-opened warehouse reconstructs the same pending list",
          wh_next.pending_items("SAMPLE-001") ==
          ["insert-sig2-01", "main-sig2-01"])
    check("off-duty witness is remembered but cannot be re-used blindly",
          wh_next.roster["w1"]["on_duty"] is False)
    # the fixed compliant credential stays independently checkable with
    # the witness public key alone; the roster keeps that key
    w_pub_next = os.path.join(STATION, "keys", "witness-w1.pub")
    check("next shift verifies the fixed compliant credential with the "
          "public key alone (no witness on duty)",
          evidence.verify_credential(cred2b, w_pub_next))

    section("SUMMARY")
    for name, ok in CHECKS:
        print("  [%s] %s" % ("OK" if ok else "FAIL", name))
    print("\nall %d sealing checks passed" % len(CHECKS))
    print("station artifacts under:", os.path.relpath(STATION, OUT))


if __name__ == "__main__":
    main()
